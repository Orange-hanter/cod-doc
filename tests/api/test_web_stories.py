"""COD-068 / COD-069: Stories tab + AI generation flow."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from cod_doc.api.web.assist_ui import assist_ui_invalidate
from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import (
    AssistAccessLevel,
    DocumentStatus,
    DocumentType,
    Plan,
    PlanSection,
    Priority,
    UserStoryStatus,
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
from cod_doc.services import doc_service, plan_service, story_service
from cod_doc.services.assist_service import policy
from tests._assist_mcp import LOCAL, assist_demo, with_db  # noqa: F401
from tests._json import as_json
from tests._roles import role

if TYPE_CHECKING:
    from cod_doc.domain.ids import ProjectId


@pytest.fixture
def stories_client(tmp_path: Path, migrate_db):
    repo = tmp_path / "stories-demo"
    (repo / ".cod-doc").mkdir(parents=True)
    db_path = repo / ".cod-doc" / "state.db"
    migrate_db(db_path)

    entry = ProjectEntry(name="demo", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()
    # Seed MASTER.md so generate-stories has docs to read.
    entry.master_path.write_text(
        "# Project Master\n\n## Sections\n- A: Auth\n- B: Search\n",
        encoding="utf-8",
    )

    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    project_db_id: int | None = None
    plan_id: int | None = None
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectRepository(session).add(
            ProjectEntity(slug="demo", title="Demo", root_path=str(repo), config={})
        )
        proj.created = now
        proj.updated = now
        session.flush()
        project_db_id = proj.row_id

        plan = PlanRepository(session).add(
            Plan(project_id=saved_row_id(proj), scope="cod-doc", principle="test-first")
        )
        plan.created = now
        plan.last_updated = now
        session.flush()
        plan_id = plan.row_id

        PlanSectionRepository(session).add(
            PlanSection(
                plan_id=saved_row_id(plan),
                letter="A",
                title="Core",
                slug="A-Core",
                position=0,
            )
        )
    engine.dispose()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield client, entry, project_db_id, plan_id


# ── Stories list page ──────────────────────────────────────────────────


def test_stories_list_renders_empty(stories_client) -> None:
    client, entry, _pid, _ = stories_client
    r = client.get(f"/p/{entry.name}/stories")
    assert r.status_code == 200
    assert "User stories" in r.text
    assert "Generate from docs" in r.text
    assert "ещё не создан" in r.text.lower() or "stories" in r.text.lower()
    # Tab strip — Stories active
    assert 'class="active" href="/p/demo/stories"' in r.text


def test_stories_list_marks_docs_newer_than_last_generation(stories_client) -> None:
    """DEBT-092: ``last_at`` со смещением, ``last_updated`` из SQLite без — страница отвечала 500."""
    client, entry, project_db_id, _ = stories_client
    db_path = entry.cod_doc_dir / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    with transactional(make_session_factory(engine)) as session:
        for key in ("docs/old", "docs/new"):
            doc_service.create(
                session,
                project_id=project_db_id,
                doc_key=key,
                type=DocumentType.GUIDE,
                status=DocumentStatus.DRAFT,
                title=key,
                author="human:test",
            )
    engine.dispose()
    with sqlite3.connect(db_path) as db:
        for key, stamp in (
            ("docs/old", "2026-05-01 09:00:00"),
            ("docs/new", "2026-05-01 11:00:00"),
        ):
            db.execute("UPDATE document SET last_updated = ? WHERE doc_key = ?", (stamp, key))
    (entry.cod_doc_dir / "story_last_gen.json").write_text(
        '{"last_at": "2026-05-01T10:00:00+00:00"}', encoding="utf-8"
    )

    r = client.get(f"/p/{entry.name}/stories")
    assert r.status_code == 200
    rows = re.findall(r'<li class="stories-context-row.*?</li>', r.text, re.DOTALL)
    fresh = {
        key: "⚡ fresh" in row for key in ("docs/old", "docs/new") for row in rows if key in row
    }
    assert fresh == {"docs/old": False, "docs/new": True}


def test_stories_list_shows_existing(stories_client) -> None:
    client, entry, project_db_id, _ = stories_client

    db_path = entry.cod_doc_dir / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        story_service.create(
            session,
            project_id=project_db_id,
            story_id="US-001",
            acted_by=role(session, project_db_id, "developer"),
            narrative="I want quick search",
            priority=Priority.HIGH,
            author="human:test",
            status=UserStoryStatus.DRAFT,
            acceptance=["search returns ≤500ms"],
        )
    engine.dispose()

    r = client.get(f"/p/{entry.name}/stories")
    assert r.status_code == 200
    assert "US-001" in r.text
    assert "developer" in r.text
    assert "I want quick search" in r.text


# ── Generate stories from docs ─────────────────────────────────────────


def test_stories_generate_returns_drafts_fragment(stories_client, monkeypatch) -> None:
    client, entry, _pid, _ = stories_client
    from cod_doc.services import ai_generate

    def fake(docs_text, *, cfg, intent="", personas=()):
        assert personas == []  # без справочника — прежний промпт
        return [
            ai_generate.StoryDraft(
                persona="developer",
                narrative="I want X so that Y",
                priority="high",
                acceptance=["criterion 1", "criterion 2"],
            ),
            ai_generate.StoryDraft(
                persona="ops",
                narrative="I want Z so that W",
                priority="medium",
            ),
        ], ai_generate.GenerationMeta(model="test/m", input_tokens=10)

    monkeypatch.setattr(ai_generate, "generate_stories", fake)

    r = client.post(
        f"/p/{entry.name}/stories/generate",
        data={"intent": "focus on auth"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    body = r.text
    assert "2 stories proposed" in body
    assert "I want X so that Y" in body
    assert "I want Z so that W" in body
    assert 'name="selected"' in body
    assert "criterion 1" in body


def test_stories_generate_surfaces_error(stories_client, monkeypatch) -> None:
    client, entry, _pid, _ = stories_client
    from cod_doc.services import ai_generate
    from cod_doc.services.ai_text import AIBackendError

    def boom(docs_text, *, cfg, intent="", personas=()):
        raise AIBackendError("rate limited")

    monkeypatch.setattr(ai_generate, "generate_stories", boom)
    r = client.post(
        f"/p/{entry.name}/stories/generate",
        data={"intent": ""},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert "AI error: rate limited" in r.text


def test_stories_save_one_failure_does_not_kill_others(stories_client, monkeypatch) -> None:
    """COD-071: savepoint isolation — second draft fails, first + third land."""
    client, entry, pid, _ = stories_client
    _seed_catalog(entry, pid)

    from cod_doc.services import story_service

    real_create = story_service.create
    call_count = {"n": 0}

    def flaky(session, **kwargs):
        call_count["n"] += 1
        if call_count["n"] == 2:
            raise RuntimeError("boom on second draft")
        return real_create(session, **kwargs)

    monkeypatch.setattr(story_service, "create", flaky)

    r = client.post(
        f"/p/{entry.name}/stories/save",
        data={
            "selected": ["0", "1", "2"],
            "acted_by-0": ["owner"],
            "acted_by-1": ["owner"],
            "acted_by-2": ["owner"],
            "narrative": ["I want A", "I want B", "I want C"],
            "priority": ["high", "medium", "low"],
            "acceptance": ["", "", ""],
        },
        follow_redirects=False,
    )
    # PER-014: draft 2 is reported with its reason instead of a silent redirect.
    assert r.status_code == 200
    assert "2 saved, 1 skipped" in r.text
    assert "boom on second draft" in r.text
    follow = client.get(f"/p/{entry.name}/stories")
    assert "I want A" in follow.text
    assert "I want C" in follow.text
    assert "I want B" not in follow.text


def test_stories_save_persists_selected(stories_client) -> None:
    client, entry, pid, _ = stories_client
    _seed_catalog(entry, pid)
    r = client.post(
        f"/p/{entry.name}/stories/save",
        data={
            "selected": ["0", "2"],
            "acted_by-0": ["owner"],
            "acted_by-2": ["владелец"],
            "narrative": ["I want A", "I want B", "I want C"],
            "priority": ["high", "medium", "low"],
            "acceptance": ["a1\na2", "b1", "c1"],
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "saved=2" in r.headers["location"]

    # Verify they exist with auto-numbered IDs
    follow = client.get(f"/p/{entry.name}/stories")
    assert "US-001" in follow.text
    assert "US-002" in follow.text
    assert "I want A" in follow.text
    assert "I want C" in follow.text
    assert "I want B" not in follow.text


def test_stories_save_without_catalog_points_to_persona_create(stories_client) -> None:
    """PER-015: без справочника текст роли не сохраняется — черновик назад с командой."""
    client, entry, _pid, _ = stories_client
    r = client.post(
        f"/p/{entry.name}/stories/save",
        data={
            "selected": ["0"],
            "persona": ["developer"],
            "narrative": ["I want A"],
            "priority": ["high"],
            "acceptance": [""],
        },
        follow_redirects=False,
    )
    assert r.status_code == 200
    assert "0 saved, 1 skipped" in r.text
    assert "cod-doc persona create" in r.text


# ── PER-014: черновики с ролями из справочника ─────────────────────────


def _seed_catalog(entry, project_db_id) -> None:
    from cod_doc.services import persona_service

    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    with transactional(make_session_factory(engine)) as session:
        for key, title, kind, aliases in [
            ("owner", "Владелец агентства", "human", ["владелец"]),
            ("platform", "Команда платформы", "internal", []),
            ("system", "Система", "system", []),
        ]:
            persona_service.create(
                session,
                project_id=project_db_id,
                key=key,
                title=title,
                kind=kind,
                aliases=aliases,
                author="human:test",
            )
    engine.dispose()


def _roles(entry, project_db_id, story_id):
    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    with transactional(make_session_factory(engine)) as session:
        roles = as_json(
            story_service.get_personas(session, project_id=project_db_id, story_id=story_id)
        )
    engine.dispose()
    return {k: [p["key"] for p in v] for k, v in roles.items()}


def test_stories_save_reports_skipped_draft_with_reason(stories_client) -> None:
    """PER-014: отказ story_service.create виден с причиной, остальные сохранены."""
    client, entry, pid, _ = stories_client
    _seed_catalog(entry, pid)
    r = client.post(
        f"/p/{entry.name}/stories/save",
        data={
            "selected": ["0", "1"],
            "narrative": ["Система должна блокировать доступ", "I want A so that B"],
            "priority": ["high", "medium"],
            "acceptance": ["", ""],
            "acted_by-0": ["system"],
            "acted_by-1": ["owner"],
            "concerns-1": ["platform"],
        },
        follow_redirects=False,
    )
    assert r.status_code == 200
    assert "правило системы требует адресата" in r.text
    assert "Система должна блокировать доступ" in r.text  # пропущенный черновик в форме
    assert _roles(entry, pid, "US-001") == {"acted_by": ["owner"], "concerns": ["platform"]}


def test_stories_generate_with_catalog_marks_and_saves_roles(stories_client, monkeypatch) -> None:
    """PER-014: ключи справочника → рёбра; неизвестная роль и правило без адресата — пометки."""
    client, entry, pid, _ = stories_client
    _seed_catalog(entry, pid)
    from cod_doc.services import ai_generate

    seen: dict[str, Any] = {}

    def fake_chat(system_prompt, user_msg, *, cfg):
        seen["user_msg"] = user_msg
        return {
            "stories": [
                {"acted_by": ["владелец"], "concerns": ["platform"], "narrative": "I want A"},
                {"acted_by": ["courier"], "narrative": "I want B"},
                {"acted_by": "system", "narrative": "Система должна C, чтобы D"},
            ]
        }, ai_generate.GenerationMeta(model="test/m")

    monkeypatch.setattr(ai_generate, "_chat_json", fake_chat)
    r = client.post(f"/p/{entry.name}/stories/generate", data={"intent": ""})
    assert r.status_code == 200
    assert "- system — Система (kind: system)" in seen["user_msg"]
    assert "3 stories proposed" in r.text
    assert "роль не из справочника: courier" in r.text
    assert "правило системы без адресата" in r.text
    assert re.search(r'<option value="owner"\s+selected', r.text)  # алиас → ключ
    assert 'name="persona"' not in r.text

    r = client.post(
        f"/p/{entry.name}/stories/save",
        data={
            "selected": ["0"],
            "narrative": ["I want A", "I want B", "Система должна C, чтобы D"],
            "priority": ["medium"] * 3,
            "acceptance": [""] * 3,
            "acted_by-0": ["owner"],
            "concerns-0": ["platform"],
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert _roles(entry, pid, "US-001") == {"acted_by": ["owner"], "concerns": ["platform"]}


# ── COD-069: story detail + generate tasks ────────────────────────────


def test_story_show_renders_detail(stories_client) -> None:
    client, entry, project_db_id, _ = stories_client

    db_path = entry.cod_doc_dir / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        story_service.create(
            session,
            project_id=project_db_id,
            story_id="US-001",
            acted_by=role(session, project_db_id, "developer"),
            narrative="I want search",
            priority=Priority.HIGH,
            author="human:test",
            acceptance=["fast"],
        )
    engine.dispose()

    r = client.get(f"/p/{entry.name}/stories/US-001")
    assert r.status_code == 200
    body = r.text
    assert "US-001" in body
    assert "I want search" in body
    assert "fast" in body  # acceptance criterion
    assert "0/0" in body  # no linked tasks yet


# --- ASI-071: «Задачи по истории» — быстрый ход generate, без прямой записи --------------

_PKG = Path(__file__).resolve().parents[2] / "cod_doc"


def test_story_tasks_generate_routes_are_gone(assist_demo: None) -> None:  # noqa: F811
    from cod_doc.api.server import app

    with_db(_story)
    with TestClient(app, follow_redirects=False) as client:
        for tail in ("generate", "save"):
            r = client.post(f"/p/demo/stories/US-001/tasks/{tail}", data={"plan_scope": "pl"})
            assert r.status_code in (404, 405), (tail, r.text)
        assert not (_PKG / "templates" / "web" / "_frag" / "task_drafts.html").exists()

        _assist_level(AssistAccessLevel.DRAFT)
        block = _tasks_block(client.get("/p/demo/stories/US-001").text)
        assert 'action="/p/demo/assist/turn"' in block
        for name, value in (("kind", "story"), ("ref", "US-001"), ("mode", "generate"),
                            ("action", "tasks")):  # fmt: skip
            assert f'name="{name}" value="{value}"' in block, name
        assert 'name="intent"' in block
        assert '<select name="plan_scope"' in block
        assert '<option value="pl">pl</option>' in block
        assert "Задачи по истории" in block
        assert "/tasks/generate" not in client.get("/p/demo/stories/US-001").text


def test_story_page_without_draft_level_explains(assist_demo: None) -> None:  # noqa: F811
    from cod_doc.api.server import app

    with_db(_story)
    with TestClient(app, follow_redirects=False) as client:
        _assist_level(AssistAccessLevel.READ)
        block = _tasks_block(client.get("/p/demo/stories/US-001").text)
        assert block, "при read — блок с пояснением"
        assert 'action="/p/demo/assist/turn"' not in block
        assert 'href="/p/demo/settings/assist"' in block

        _assist_level(AssistAccessLevel.OFF)
        page = client.get("/p/demo/stories/US-001").text
        assert _tasks_block(page) == ""
        assert "Задачи по истории" not in page


def _story(s: Any, pid: ProjectId) -> None:
    story_service.create(
        s, project_id=pid, story_id="US-001", acted_by=role(s, pid, "аналитик"),
        narrative="Хочу выгружать отчёт", priority=Priority.MEDIUM, author="human:a",
        acceptance=["Отчёт открывается в таблице"],
    )  # fmt: skip
    plan_service.create_plan(s, project_id=pid, scope="pl", principle=None, author="human:a")


def _assist_level(value: AssistAccessLevel) -> None:
    with_db(
        lambda s, pid: policy.policy_set(
            s, pid, caller=LOCAL, access_level=value, cfg=Config.load()
        )
    )
    assist_ui_invalidate("demo")


def _tasks_block(html: str) -> str:
    m = re.search(r'<section class="task-card" id="story-tasks-action">.*?</section>', html, re.S)
    return m.group(0) if m else ""


def test_story_show_404_unknown(stories_client) -> None:
    client, entry, *_ = stories_client
    r = client.get(f"/p/{entry.name}/stories/US-999")
    assert r.status_code == 404


# ── COD-060: import from folder ───────────────────────────────────────


def test_import_master_scan_returns_draft(stories_client, monkeypatch) -> None:
    client, entry, _pid, _ = stories_client

    # Plant a file the walker should pick up.
    (entry.cod_doc_dir.parent / "README.md").write_text("# Demo repo", encoding="utf-8")

    from cod_doc.services import ai_generate

    def fake(files, *, cfg, intent=""):
        assert files, "walker should have found README.md"
        return ai_generate.MasterDraft(
            master_md="# Project Master\n\n## A: Auth\n- README.md — entry point",
            coverage_tasks=[
                ai_generate.TaskDraft(
                    title="Document auth flow",
                    type="docs",
                    priority="medium",
                    section_letter="A",
                )
            ],
            files_seen=[p for p, _ in files],
        ), ai_generate.GenerationMeta(model="test/m")

    monkeypatch.setattr(ai_generate, "generate_master_from_folder", fake)

    r = client.post(
        f"/p/{entry.name}/import_master/scan",
        data={"intent": ""},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    body = r.text
    assert "Project Master" in body
    assert "Document auth flow" in body
    assert "Files scanned" in body
    assert "README.md" in body


def test_import_master_save_writes_file_and_creates_tasks(stories_client) -> None:
    client, entry, _pid, _ = stories_client

    new_master = "# New Master\n\n## Sections\n- A: Done"
    r = client.post(
        f"/p/{entry.name}/import_master/save",
        data={
            "master_md": new_master,
            "write_master": "on",
            "plan_scope": "cod-doc",
            "selected": ["0"],
            "title": ["Document auth flow"],
            "type": ["docs"],
            "priority": ["medium"],
            "section_letter": ["A"],
            "description": [""],
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert "tasks_saved=1" in r.headers["location"]
    # File on disk was overwritten.
    assert entry.master_path.read_text() == new_master


def test_import_master_save_rejects_empty_master(stories_client) -> None:
    client, entry, *_ = stories_client
    r = client.post(
        f"/p/{entry.name}/import_master/save",
        data={"master_md": "  "},
    )
    assert r.status_code == 400


# ── ADO-149: полоса «назад» и соседние истории ────────────────────────


def test_story_back_bar_neighbours(stories_client) -> None:
    client, entry, project_db_id, _ = stories_client
    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    with transactional(make_session_factory(engine)) as session:
        for sid in ("US-010", "US-002", "US-001"):
            story_service.create(
                session,
                project_id=project_db_id,
                story_id=sid,
                acted_by=role(session, project_db_id, "dev"),
                narrative=f"story {sid}",
                priority=Priority.LOW,
                author="human:test",
            )
    engine.dispose()

    page = client.get(f"/p/{entry.name}/stories/US-002").text
    assert 'href="/p/demo/stories" data-back' in page
    assert 'class="back-bar-label">Stories</span>' in page
    assert 'class="back-bar-pos" title="2 of 3"' in page
    assert 'href="/p/demo/stories/US-001" rel="prev"' in page
    assert 'href="/p/demo/stories/US-010" rel="next"' in page


# ── ADO-142: живые ссылки в критериях приёмки ─────────────────────────


def test_story_criteria_link_existing_targets_only(stories_client) -> None:
    client, entry, project_db_id, _ = stories_client
    Config.load().set_project_repo_url("demo", "https://github.com/o/r")
    (entry.root / "README.md").write_text("# demo\n", encoding="utf-8")

    db_path = entry.cod_doc_dir / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        story_service.create(
            session,
            project_id=project_db_id,
            story_id="US-001",
            acted_by=role(session, project_db_id, "developer"),
            narrative="I want links",
            priority=Priority.HIGH,
            author="human:test",
            acceptance=[
                "Смёржено в #1, описано в README.md",
                "Правка в server/invented.ts, см. US-001 и US-404",
            ],
        )
    engine.dispose()

    body = client.get(f"/p/{entry.name}/stories/US-001").text
    assert 'href="https://github.com/o/r/issues/1"' in body
    assert 'href="https://github.com/o/r/blob/HEAD/README.md"' in body
    # Несуществующие файл и история — текст, а не битая ссылка.
    assert "server/invented.ts" in body
    assert "invented.ts</a>" not in body
    assert 'href="/p/demo/stories/US-001">US-001</a>' in body
    assert "/stories/US-404" not in body


def test_key_shared_by_task_and_story_stays_text(stories_client) -> None:
    """ADO-142: ключ есть и у задачи, и у истории — какую имели в виду, не понять."""
    from sqlalchemy import select

    from cod_doc.domain.entities import TaskType
    from cod_doc.infra.models import PlanSectionModel
    from cod_doc.services import task_service

    client, entry, project_db_id, plan_id = stories_client
    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    try:
        with transactional(make_session_factory(engine)) as session:
            section_id = session.execute(
                select(PlanSectionModel.row_id).where(PlanSectionModel.plan_id == plan_id)
            ).scalar_one()
            task = task_service.create(
                session,
                project_id=project_db_id,
                plan_id=plan_id,
                section_id=section_id,
                title="Same key as the story",
                type=TaskType.FEATURE,
                priority=Priority.LOW,
                author="human:test",
                id_prefix="US",
            )
            assert task.task_id == "US-001"
            story_service.create(
                session,
                project_id=project_db_id,
                story_id="US-001",
                acted_by=role(session, project_db_id, "dev"),
                narrative="collision",
                priority=Priority.LOW,
                author="human:test",
                acceptance=["см. US-001"],
            )
    finally:
        engine.dispose()

    body = client.get(f"/p/{entry.name}/stories/US-001").text
    assert "см. US-001" in body
    assert ">US-001</a>" not in body


# ── COR-033: переходы состояния ───────────────────────────────────────


def test_story_page_offers_allowed_transitions(stories_client) -> None:
    """Кнопка на каждый переход, поле причины — у возвратов; отказ машины — 409, а не 500."""
    client, entry, project_db_id, _ = stories_client
    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    with transactional(make_session_factory(engine)) as session:
        story_service.create(
            session,
            project_id=project_db_id,
            story_id="US-001",
            acted_by=role(session, project_db_id, "dev"),
            narrative="n",
            priority=Priority.LOW,
            author="human:test",
        )
    engine.dispose()
    url = f"/p/{entry.name}/stories/US-001"

    def buttons() -> list[tuple[str, bool, str]]:
        """(цель, требует ли причину, подпись) каждой формы перехода."""
        forms = re.findall(
            rf'action="{url}/status".*?</form>', client.get(url).text, flags=re.DOTALL
        )
        return [
            (
                re.findall(r'name="new_status" value="(\w+)"', f)[0],
                'name="reason" required' in f,
                re.findall(r"<button[^>]*>([^<]+)</button>", f)[0],
            )
            for f in forms
        ]

    def move(to: str, reason: str = "") -> int:
        data = {"new_status": to, "reason": reason}
        return client.post(f"{url}/status", data=data, follow_redirects=False).status_code

    assert buttons() == [("ready", False, "Готова к работе"), ("deferred", False, "Отложить")]
    assert move("accepted") == 409
    assert [move(to) for to in ("ready", "in_progress", "in_review")] == [303] * 3
    assert "l-tag-warn" in client.get(url).text
    assert buttons() == [
        ("accepted", False, "Принять"),
        ("in_progress", True, "Вернуть в работу"),
    ]
    assert move("in_progress", "  ") == 409
    assert move("accepted") == 303
    assert "l-tag-ok" in client.get(url).text
    assert move("delivered") == 303
    assert buttons() == [("accepted", True, "Снять доставку")]
    assert move("accepted", "сбой оплаты") == 303
