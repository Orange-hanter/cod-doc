"""WEB-004: plans list + plan detail (Progress / Next batch / Mermaid)."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import (
    Plan,
    PlanSection,
    Priority,
    TaskType,
    saved_row_id,
)
from cod_doc.domain.entities import (
    Project as ProjectEntity,
)
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.repositories import (
    PlanRepository,
    PlanSectionRepository,
    ProjectRepository,
)
from cod_doc.services import task_service as tasks
from tests._task_scope import add_plan, sole_project_id

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def plans_client(tmp_path: Path, migrate_db):
    repo = tmp_path / "plans-demo"
    (repo / ".cod-doc").mkdir(parents=True)
    db_path = repo / ".cod-doc" / "state.db"
    migrate_db(db_path)

    entry = ProjectEntry(name="demo", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()

    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    plan_id = None
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectRepository(session).add(
            ProjectEntity(slug="demo", title="Demo", root_path=str(repo), config={})
        )
        proj.created = now
        proj.updated = now
        session.flush()

        plan = PlanRepository(session).add(
            Plan(project_id=saved_row_id(proj), scope="payments", principle="test-first")
        )
        plan.created = now
        plan.last_updated = now
        session.flush()
        plan_id = plan.row_id

        section = PlanSectionRepository(session).add(
            PlanSection(
                plan_id=saved_row_id(plan),
                letter="A",
                title="Schema",
                slug="schema",
                position=0,
            )
        )
        session.flush()

        # Two pending + one done so progress is meaningful.
        for _ in range(2):
            tasks.create(
                session,
                project_id=saved_row_id(proj),
                plan_id=plan.row_id,
                section_id=section.row_id,
                title=f"Pending {_}",
                type=TaskType.FEATURE,
                priority=Priority.HIGH,
                author="human:dakh",
                id_prefix="PAY",
            )
        d = tasks.create(
            session,
            project_id=saved_row_id(proj),
            plan_id=plan.row_id,
            section_id=section.row_id,
            title="Closed task",
            type=TaskType.TEST,
            priority=Priority.LOW,
            author="human:dakh",
            id_prefix="PAY",
        )
        tasks.complete(
            session, task_id=d.task_id, author="human:dakh", project_id=sole_project_id(session)
        )
    engine.dispose()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield client, entry, plan_id


# ── /p/{slug}/plans ──────────────────────────────────────────────────────


def test_plans_list_renders_seed_plan(plans_client) -> None:
    client, entry, _ = plans_client
    r = client.get(f"/p/{entry.name}/plans")
    assert r.status_code == 200
    assert "payments" in r.text
    assert "test-first" in r.text
    # 1 done out of 3 = 33%
    assert 'style="width: 33%"' in r.text
    assert 'class="active" href="/p/demo/plans"' in r.text


def test_plans_list_archives_done_and_empty_plans(plans_client) -> None:
    """TSR-019: завершённые и пустые планы — в свёрнутом «Архиве» под активными."""
    client, entry, _ = plans_client
    db_path = f"{entry.path}/.cod-doc/state.db"
    add_plan(db_path, "old-done", closed_tasks=1)
    add_plan(db_path, "blank", closed_tasks=0)
    body = client.get(f"/p/{entry.name}/plans").text
    archive = re.search(r'<details class="plans-archive">(.*?)</details>', body, re.DOTALL)
    assert archive is not None
    assert "Архив · 2" in archive.group(1)
    assert ">old-done<" in archive.group(1)
    assert ">blank<" in archive.group(1)
    assert ">payments<" not in archive.group(1)
    assert body.index(">payments<") < archive.start()
    assert "3 plans." in body


def test_plans_list_db_absent_warning(tmp_path: Path) -> None:
    repo = tmp_path / "no-db-plans"
    repo.mkdir()
    entry = ProjectEntry(name="bare", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get(f"/p/{entry.name}/plans")
    assert r.status_code == 200
    assert "DB-проект не инициализирован" in r.text


# ── /p/{slug}/plans/{plan_id} ────────────────────────────────────────────


def test_plan_show_renders_progress_and_sections(plans_client) -> None:
    client, entry, plan_id = plans_client
    r = client.get(f"/p/{entry.name}/plans/{plan_id}")
    assert r.status_code == 200
    assert "payments" in r.text
    # Section with letter A and title Schema visible
    assert ">A<" in r.text
    assert "Schema" in r.text
    # Progress: 1/3 done
    assert "1 / 3" in r.text or "1/3" in r.text


def test_plan_show_percent_counts_cancelled_as_closed(plans_client) -> None:
    """ai-review #87 (major): страница считала процент как `done / total`.

    План, где одна задача сделана, а остальные отменены, по ADO-078 закрыт
    целиком (статус DONE), но рисовал «1 / 3 (33%)» и полосу на треть. Процент
    должен отвечать на тот же вопрос, что и статус, — «сколько закрыто».
    """
    from pathlib import Path

    from sqlalchemy import select

    from cod_doc.domain.entities import TaskStatus
    from cod_doc.infra.models import TaskModel

    client, entry, plan_id = plans_client
    engine = make_engine(f"sqlite:///{Path(entry.path) / '.cod-doc' / 'state.db'}")
    with transactional(make_session_factory(engine)) as session:
        open_ids = session.execute(
            select(TaskModel.task_id).where(
                TaskModel.plan_id == plan_id, TaskModel.status != TaskStatus.DONE.value
            )
        ).scalars()
        for task_id in list(open_ids):
            tasks.update_status(
                session,
                task_id=task_id,
                new_status=TaskStatus.CANCELLED,
                author="human:test",
                project_id=sole_project_id(session),
            )
    engine.dispose()

    r = client.get(f"/p/{entry.name}/plans/{plan_id}")
    assert r.status_code == 200
    assert "<strong>Closed:</strong> 100%" in r.text
    assert "<strong>Cancelled:</strong> 2" in r.text
    assert "width: 100%" in r.text


def test_plan_show_renders_ready_block(plans_client) -> None:
    client, entry, plan_id = plans_client
    r = client.get(f"/p/{entry.name}/plans/{plan_id}")
    assert ">Next batch (ready to start)<" in r.text
    # Pending task is in the ready block
    assert "PAY-001" in r.text
    # complete button wired
    assert 'hx-post="/p/demo/tasks/PAY-001/complete"' in r.text


def test_plan_show_renders_mermaid_export(plans_client) -> None:
    """COD-061: dependency graph renders as <div class="mermaid"> for client-side mermaid.js."""
    client, entry, plan_id = plans_client
    r = client.get(f"/p/{entry.name}/plans/{plan_id}")
    assert 'class="mermaid"' in r.text
    assert "graph TD" in r.text
    # Raw markdown fence markers are consumed by the renderer.
    assert "```mermaid" not in r.text


def test_base_loads_mermaid_when_diagram_present(plans_client) -> None:
    """COD-061: mermaid.js loader is in <head>, gated on .mermaid presence.

    ADO-233: по умолчанию грузится вендорная сборка, а не CDN.
    """
    client, entry, plan_id = plans_client
    r = client.get(f"/p/{entry.name}/plans/{plan_id}")
    assert "/static/vendor/mermaid.min.js" in r.text
    assert "querySelectorAll('.mermaid')" in r.text


def test_plan_show_404_unknown_plan(plans_client) -> None:
    client, entry, _ = plans_client
    r = client.get(f"/p/{entry.name}/plans/9999")
    assert r.status_code == 404


def test_plan_show_section_lists_tasks_inside(plans_client) -> None:
    """COD-064: each section block expands to show its tasks (id + title)."""
    client, entry, plan_id = plans_client
    r = client.get(f"/p/{entry.name}/plans/{plan_id}")
    assert r.status_code == 200
    # WUI-009: задачи секции — строки кита Ledger (раньше таблица section-tasks)
    for task_id in ("PAY-001", "PAY-002", "PAY-003"):
        assert f'data-task-id="{task_id}"' in r.text
    # Done task gets the "ok"-toned status tag
    assert '<span class="l-tag l-tag-ok">done</span>' in r.text
    # Each section is wrapped in <details> (группа кита)
    assert '<details class="l-group"' in r.text
    # Section with in-progress/pending tasks opens by default (1+ pending)
    assert "open" in r.text


def test_plan_show_section_with_no_tasks_says_so(plans_client, tmp_path: Path, migrate_db) -> None:
    """A plan section without tasks still renders, with an empty placeholder."""
    client, entry, _plan_id = plans_client

    # Add a fresh empty plan with one section, no tasks.
    repo = tmp_path / "plans-demo"
    db_path = repo / ".cod-doc" / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    new_plan_id: int | None = None
    with transactional(factory) as session:
        proj = ProjectRepository(session).get_by_slug(entry.name)
        assert proj is not None and proj.row_id is not None
        now = datetime.now(UTC)
        plan = PlanRepository(session).add(
            Plan(project_id=proj.row_id, scope="empty-plan", principle="test-first")
        )
        plan.created = now
        plan.last_updated = now
        session.flush()
        new_plan_id = plan.row_id
        PlanSectionRepository(session).add(
            PlanSection(
                plan_id=saved_row_id(plan),
                letter="A",
                title="Empty",
                slug="empty",
                position=0,
            )
        )
    engine.dispose()

    r = client.get(f"/p/{entry.name}/plans/{new_plan_id}")
    assert r.status_code == 200
    assert "В этой секции нет задач" in r.text


def test_plan_freeze_creates_doc_and_redirects(plans_client) -> None:
    """COD-052: POST /freeze creates an EXECUTION_LOG and redirects to it."""
    client, entry, plan_id = plans_client
    r = client.post(f"/p/{entry.name}/plans/{plan_id}/freeze", follow_redirects=False)
    assert r.status_code == 303
    location = r.headers["location"]
    assert "/docs/frozen/payments/" in location

    # Following the redirect renders the frozen doc page with the projection body.
    follow = client.get(location)
    assert follow.status_code == 200
    assert "Frozen projection" in follow.text
    assert "Progress overview" in follow.text


def test_plan_freeze_unknown_plan_404(plans_client) -> None:
    client, entry, _ = plans_client
    r = client.post(f"/p/{entry.name}/plans/9999/freeze", follow_redirects=False)
    assert r.status_code == 404


def test_plan_show_renders_freeze_button(plans_client) -> None:
    client, entry, plan_id = plans_client
    r = client.get(f"/p/{entry.name}/plans/{plan_id}")
    assert "Freeze projection" in r.text
    assert f"/p/{entry.name}/plans/{plan_id}/freeze" in r.text


def test_plan_show_cross_project_404(plans_client, tmp_path: Path, migrate_db) -> None:
    """Plan from project A must not be accessible via project B's URL."""
    client, _entry_a, plan_id = plans_client

    # Create a second project
    repo_b = tmp_path / "other-proj"
    (repo_b / ".cod-doc").mkdir(parents=True)
    db_b = repo_b / ".cod-doc" / "state.db"
    migrate_db(db_b)

    import cod_doc.api.deps as deps

    cfg = deps.get_config()
    entry_b = ProjectEntry(name="other", path=str(repo_b))
    cfg.add_project(entry_b)

    engine = make_engine(f"sqlite:///{db_b}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj_b = ProjectRepository(session).add(
            ProjectEntity(slug="other", title="Other", root_path=str(repo_b), config={})
        )
        proj_b.created = now
        proj_b.updated = now
    engine.dispose()

    # Plan from `demo` (id=plan_id) accessed via `other` slug → 404.
    r = client.get(f"/p/{entry_b.name}/plans/{plan_id}")
    assert r.status_code == 404


def test_plan_show_404_for_plan_of_another_project(plans_client) -> None:
    """AFT-023: plan_id — row_id на всю БД; план другого проекта той же БД по
    URL проекта ``demo`` не показывается и не замораживается — оба маршрута 404."""
    from pathlib import Path

    client, entry, _plan_id = plans_client
    db_path = Path(entry.cod_doc_dir) / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        other = ProjectRepository(session).add(
            ProjectEntity(slug="other", title="Other", root_path="/tmp/other", config={})
        )
        session.flush()
        foreign = PlanRepository(session).add(
            Plan(project_id=saved_row_id(other), scope="foreign", principle="x")
        )
        session.flush()
        foreign_id = foreign.row_id
    engine.dispose()

    r = client.get(f"/p/{entry.name}/plans/{foreign_id}")
    assert r.status_code == 404
    r = client.post(f"/p/{entry.name}/plans/{foreign_id}/freeze", follow_redirects=False)
    assert r.status_code == 404


def test_plan_show_has_back_bar(plans_client) -> None:
    """ADO-149: полоса «назад» и на странице плана."""
    client, entry, plan_id = plans_client
    page = client.get(f"/p/{entry.name}/plans/{plan_id}").text
    assert 'href="/p/demo/plans" data-back' in page
    assert 'class="back-bar-label">Plans</span>' in page


def test_plan_neighbours_link_by_row_id_and_show_scope(plans_client) -> None:
    """ADO-149: шаг к соседнему плану — по row_id, подпись — его scope."""
    client, entry, plan_id = plans_client
    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    try:
        with transactional(make_session_factory(engine)) as session:
            now = datetime.now(UTC)
            other = PlanRepository(session).add(
                Plan(project_id=sole_project_id(session), scope="zz-later", principle="x")
            )
            other.created = now
            other.last_updated = now
            session.flush()
            other_id = other.row_id
    finally:
        engine.dispose()
    page = client.get(f"/p/{entry.name}/plans/{plan_id}").text
    assert f'href="/p/demo/plans/{other_id}" rel="next" title="Next: zz-later"' in page
    assert '<span class="back-bar-key">zz-later</span>' in page
