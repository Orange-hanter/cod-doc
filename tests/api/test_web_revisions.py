"""WEB-021: revisions log page (`/p/{slug}/revisions`).

Verifies:
- Project-wide log renders newest-first.
- `?entity_kind=task` narrows to TASK revisions only.
- `?entity_kind=task&entity_id=<row_id>` further narrows to one entity.
- Invalid entity_kind warns and renders all.
- DB-not-initialised → graceful warning, no crash.
- The Revisions tab is now live (anchor, not span.tab-disabled).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import (
    DocumentStatus,
    DocumentType,
    EntityKind,
    Plan,
    PlanSection,
    Priority,
    TaskStatus,
    TaskType,
    saved_row_id,
)
from cod_doc.domain.entities import (
    Project as ProjectEntity,
)
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.infra.repositories import (
    PlanRepository,
    PlanSectionRepository,
    ProjectRepository,
)
from cod_doc.services import doc_service, revision_service
from cod_doc.services import task_service as tasks
from cod_doc.services.curator_ops import CURATOR_OPS, ApplyContext
from tests._assist_mcp import assist_demo, with_db  # noqa: F401
from tests._roles import role
from tests._task_scope import sole_project_id

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from cod_doc.domain.ids import ProjectId


@pytest.fixture
def revisions_client(tmp_path: Path, migrate_db):
    repo = tmp_path / "rev-demo"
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
    seeded_task_id = None
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectRepository(session).add(
            ProjectEntity(slug="demo", title="Demo", root_path=str(repo), config={})
        )
        proj.created = now
        proj.updated = now
        session.flush()

        plan = PlanRepository(session).add(
            Plan(project_id=saved_row_id(proj), scope="rev-bootstrap", principle="test-first")
        )
        plan.created = now
        plan.last_updated = now
        session.flush()

        section = PlanSectionRepository(session).add(
            PlanSection(
                plan_id=saved_row_id(plan),
                letter="A",
                title="Section A",
                slug="section-a",
                position=0,
            )
        )
        session.flush()

        # Create + transition a task → produces several REVISIONS.
        t = tasks.create(
            session,
            project_id=saved_row_id(proj),
            plan_id=plan.row_id,
            section_id=section.row_id,
            title="Revision target",
            type=TaskType.FEATURE,
            priority=Priority.HIGH,
            author="human:dakh",
            id_prefix="REV",
        )
        seeded_task_id = t.row_id
        tasks.update_status(
            session,
            task_id=t.task_id,
            new_status=TaskStatus.IN_PROGRESS,
            author="human:dakh",
            reason="started",
            via_checkout=True,
            project_id=sole_project_id(session),
        )
        tasks.complete(
            session, task_id=t.task_id, author="human:dakh", project_id=sole_project_id(session)
        )
    engine.dispose()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield client, entry, seeded_task_id


# ── Read-side ────────────────────────────────────────────────────────────


def test_revisions_log_renders_seeded_history(revisions_client) -> None:
    client, entry, _ = revisions_client
    r = client.get(f"/p/{entry.name}/revisions")
    assert r.status_code == 200
    # 3 revisions for the seeded task: create + status + complete
    assert "task#" in r.text
    assert "human:dakh" in r.text
    # Tab strip is now active for revisions
    assert 'class="active" href="/p/demo/revisions"' in r.text


def test_revisions_filter_by_entity_kind(revisions_client) -> None:
    client, entry, _ = revisions_client
    r = client.get(f"/p/{entry.name}/revisions?entity_kind=task")
    assert r.status_code == 200
    assert "task#" in r.text


def test_revisions_filter_by_entity_kind_and_id(revisions_client) -> None:
    client, entry, task_row_id = revisions_client
    r = client.get(f"/p/{entry.name}/revisions?entity_kind=task&entity_id={task_row_id}")
    assert r.status_code == 200
    assert f"task#{task_row_id}" in r.text


def test_revisions_invalid_entity_kind_warns(revisions_client) -> None:
    client, entry, _ = revisions_client
    r = client.get(f"/p/{entry.name}/revisions?entity_kind=garbage")
    assert r.status_code == 200
    assert "Неизвестное значение entity_kind" in r.text
    # Falls back to "all" — seeded revisions still visible
    assert "task#" in r.text


def test_revisions_db_absent_renders_warning(tmp_path: Path) -> None:
    repo = tmp_path / "no-db-rev"
    repo.mkdir()
    entry = ProjectEntry(name="bare", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get(f"/p/{entry.name}/revisions")
    assert r.status_code == 200
    assert "DB-проект не инициализирован" in r.text


def test_revisions_404_unknown_project(revisions_client) -> None:
    client, _, _ = revisions_client
    r = client.get("/p/nope/revisions")
    assert r.status_code == 404


def test_diff_preview_shows_cyrillic_not_escapes() -> None:
    """JSON-diff, записанный с ensure_ascii=True, в превью читается кириллицей."""
    import json

    from cod_doc.services.revision_service import diff_preview as _diff_preview

    stored = json.dumps({"op": "set_topic", "old": "Хранение", "new": "Агент"})
    assert "\\u0425" in stored
    assert _diff_preview(stored) == '{"op": "set_topic", "old": "Хранение", "new": "Агент"}'


def test_diff_preview_keeps_non_json_and_truncates() -> None:
    import json

    from cod_doc.services.revision_service import DIFF_PREVIEW_CHARS as _PREVIEW_CHARS
    from cod_doc.services.revision_service import diff_preview as _diff_preview

    assert _diff_preview("--- a\n+++ b\n@@ -1 +1 @@") == "--- a"
    assert _diff_preview(None) == ""
    # JSON без \\u-escape показывается байт-в-байт, как записан.
    assert _diff_preview('{"op":"x","n":1}') == '{"op":"x","n":1}'
    assert _diff_preview("true") == "true"
    # \\u в JSON-скаляре или не-JSON тексте не переписывается.
    assert _diff_preview('"\\u0425"') == '"\\u0425"'
    assert _diff_preview("path C:\\users\\u1") == "path C:\\users\\u1"
    # Слишком большой diff не парсится: первая строка как есть.
    from cod_doc.services.revision_service import DIFF_PREVIEW_PARSE_MAX

    big = json.dumps({"op": "Х", "body": "x" * DIFF_PREVIEW_PARSE_MAX})
    assert _diff_preview(big).startswith('{"op": "\\u0425"')
    preview = _diff_preview('{"body": "' + "я" * 500 + '"}')
    assert len(preview) == _PREVIEW_CHARS
    # Режется по символам, а не по байтам: многобайтовая буква не рвётся.
    assert preview == '{"body": "' + "я" * (_PREVIEW_CHARS - len('{"body": "'))


def test_revisions_page_escapes_diff_preview(revisions_client) -> None:
    """Превью diff на странице экранируется: в diff попадает пользовательский ввод."""
    import json

    from sqlalchemy import select

    from cod_doc.infra.models import ProjectModel
    from cod_doc.services import revision_service

    client, entry, task_row_id = revisions_client
    engine = make_engine(f"sqlite:///{entry.path}/.cod-doc/state.db")
    try:
        with transactional(make_session_factory(engine)) as session:
            pid = session.execute(
                select(ProjectModel.row_id).where(ProjectModel.slug == "demo")
            ).scalar_one()
            revision_service.write(
                session,
                project_id=pid,
                entity_kind=EntityKind.TASK,
                entity_id=task_row_id,
                author="human:test",
                diff=json.dumps({"op": "create", "name": "<script>alert(1)</script>Хранение"}),
            )
    finally:
        engine.dispose()
    page = client.get("/p/demo/revisions").text
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;Хранение" in page


# ── ADO-124: сущность ревизии — публичный ключ и ссылка, не row_id ───────


def _write_raw_revision(entry, kind: EntityKind, entity_id: int) -> None:
    """Ревизия на произвольный row_id — как в журнале после удаления сущности."""
    from sqlalchemy import select

    from cod_doc.infra.models import ProjectModel
    from cod_doc.services import revision_service

    engine = make_engine(f"sqlite:///{entry.path}/.cod-doc/state.db")
    try:
        with transactional(make_session_factory(engine)) as session:
            pid = session.execute(
                select(ProjectModel.row_id).where(ProjectModel.slug == "demo")
            ).scalar_one()
            revision_service.write(
                session,
                project_id=pid,
                entity_kind=kind,
                entity_id=entity_id,
                author="human:test",
                diff="{}",
            )
    finally:
        engine.dispose()


def test_revision_links_task_by_public_id_into_sheet(revisions_client) -> None:
    client, entry, task_row_id = revisions_client
    page = client.get(f"/p/{entry.name}/revisions?entity_kind=task").text
    assert 'href="/p/demo/tasks/REV-001" data-peek' in page
    assert ">task REV-001</a>" in page
    # row_id остаётся в подсказке: фильтр ?entity_id= работает по нему.
    assert f"(task#{task_row_id})" in page
    # Ссылки на внутренний row_id нет — /tasks/<row_id> был бы 404.
    assert f'href="/p/demo/tasks/{task_row_id}"' not in page


def test_revision_links_document_section_story_adr(revisions_client) -> None:
    from cod_doc.domain.entities import (
        DocumentStatus,
        DocumentType,
        Sensitivity,
        UserStoryStatus,
    )
    from cod_doc.services import adr_service, story_service
    from cod_doc.services import doc_service as docs

    client, entry, _ = revisions_client
    engine = make_engine(f"sqlite:///{entry.path}/.cod-doc/state.db")
    try:
        with transactional(make_session_factory(engine)) as session:
            pid = sole_project_id(session)
            doc = docs.create(
                session,
                project_id=pid,
                doc_key="modules/rev/spec",
                type=DocumentType.MODULE_SPEC,
                status=DocumentStatus.ACTIVE,
                title="Rev spec",
                author="human:dakh",
                owner="human:dakh",
                sensitivity=Sensitivity.INTERNAL,
                preamble="p",
            )
            docs.add_section(
                session,
                project_id=pid,
                document_id=saved_row_id(doc),
                anchor="api",
                heading="API",
                level=2,
                position=0,
                body="b",
                author="human:dakh",
            )
            story_service.create(
                session,
                project_id=pid,
                story_id="US-901",
                acted_by=role(session, pid, "dev"),
                narrative="As a dev I want links",
                priority=Priority.MEDIUM,
                author="human:dakh",
                status=UserStoryStatus.DRAFT,
            )
            adr_service.create(
                session, project_id=pid, title="Links in log", author="human:dakh", adr_id="ADR-901"
            )
    finally:
        engine.dispose()

    page = client.get(f"/p/{entry.name}/revisions").text
    assert 'href="/p/demo/docs/modules/rev/spec" data-peek' in page
    assert 'href="/p/demo/docs/modules/rev/spec#api" data-peek' in page
    assert ">section modules/rev/spec#api</a>" in page
    # У истории и ADR нет шторки — обычная ссылка на страницу.
    assert 'href="/p/demo/stories/US-901" title=' in page
    assert 'href="/p/demo/adr/ADR-901" title=' in page


def test_revision_of_missing_entity_is_plain_text(revisions_client) -> None:
    client, entry, _ = revisions_client
    _write_raw_revision(entry, EntityKind.TASK, 999_999)
    page = client.get(f"/p/{entry.name}/revisions?entity_kind=task&entity_id=999999").text
    assert '<span class="muted" title="сущность не найдена — удалена">task#999999</span>' in page
    assert "/tasks/999999" not in page


def test_revision_of_kind_without_page_stays_plain(revisions_client) -> None:
    """task_doc, link и прочие без своей страницы — `kind#id` без ссылки и без «удалена»."""
    client, entry, _ = revisions_client
    _write_raw_revision(entry, EntityKind.LINK, 4242)
    page = client.get(f"/p/{entry.name}/revisions?entity_kind=link").text
    assert "link#4242" in page
    assert "не найдена" not in page


# --- ASI-075: страница одной ревизии -------------------------------------------------------


def seed_guide_edit(body: str = "первая\nновый текст <b>жирный</b>\nконец") -> str:
    """Документ guide в проекте demo, секция intro переписана; ``revision_id`` правки."""

    def run(s: Any, pid: ProjectId) -> str:
        doc = doc_service.create(
            s, project_id=pid, doc_key="guide", type=DocumentType.GUIDE,
            status=DocumentStatus.DRAFT, title="Guide", author="human:a",
        )  # fmt: skip
        assert doc.row_id is not None
        doc_service.add_section(
            s, project_id=pid, document_id=doc.row_id, anchor="intro", heading="Intro",
            level=2, position=0, body="первая\nстарый текст\nконец", author="human:a",
        )  # fmt: skip
        doc_service.patch_section(
            s, project_id=pid, document_id=doc.row_id, anchor="intro", new_body=body,
            author="human:editor", reason="уточнил вступление",
        )  # fmt: skip
        return revision_service.list_for_project(s, pid, limit=1)[0].revision_id

    return str(with_db(run))


def annotate(revision_id: str) -> None:
    with_db(
        lambda s, pid: CURATOR_OPS["revision_annotate"].apply(
            s, pid,
            {"revision_id": revision_id, "summary": "Вступление <i>короче</i>",
             "questions": ["Зачем убрали пример?"]},
            "human:web", ApplyContext(),
        )
    )  # fmt: skip


@pytest.fixture
def demo_client(assist_demo: None) -> Iterator[TestClient]:  # noqa: F811
    from cod_doc.api.server import app

    with TestClient(app, follow_redirects=False) as client:
        yield client


def test_revision_page_shows_full_diff(demo_client: TestClient) -> None:
    rid = seed_guide_edit()
    r = demo_client.get(f"/p/demo/revisions/{rid}")
    assert r.status_code == 200, r.text
    assert f'<main class="content" data-assist-kind="revision" data-assist-ref="{rid}"' in r.text
    # заголовки, склеенные хранением (lineterm=""), разлеплены построчно
    assert '<span class="l-diff-ctx">+++ section:guide#intro</span>' in r.text
    assert '<span class="l-diff-ctx">@@ -1,3 +1,3 @@</span>' in r.text
    assert '<span class="l-diff-del">-старый текст</span>' in r.text
    assert '<span class="l-diff-add">+новый текст &lt;b&gt;жирный&lt;/b&gt;</span>' in r.text
    assert "<b>жирный</b>" not in r.text
    assert "human:editor" in r.text
    assert "уточнил вступление" in r.text
    assert 'href="/p/demo/docs/guide#intro"' in r.text
    assert "<time" in r.text


def test_revision_page_404_for_foreign_or_unknown(demo_client: TestClient) -> None:
    seed_guide_edit()
    assert demo_client.get("/p/demo/revisions/01J0000000000000000000000Z").status_code == 404

    def foreign(s: Any, _pid: int) -> str:
        other = ProjectModel(slug="other", title="Other", root_path="/nowhere", config_json={})
        s.add(other)
        s.flush()
        doc_service.create(
            s, project_id=other.row_id, doc_key="secret", type=DocumentType.GUIDE,
            status=DocumentStatus.DRAFT, title="Secret", author="human:b",
        )  # fmt: skip
        return revision_service.list_for_project(s, other.row_id, limit=1)[0].revision_id

    rid = str(with_db(foreign))
    r = demo_client.get(f"/p/demo/revisions/{rid}")
    assert r.status_code == 404
    assert "Secret" not in r.text


def test_log_rows_link_to_revision_page(demo_client: TestClient) -> None:
    rid = seed_guide_edit()
    r = demo_client.get("/p/demo/revisions")
    assert r.status_code == 200, r.text
    assert f'href="/p/demo/revisions/{rid}"' in r.text
    row = re.search(rf'<tr[^>]*data-assist-ref="{rid}"[^>]*>', r.text)
    assert row is not None, r.text
    assert 'data-assist-kind="revision"' in row.group(0)


def test_annotations_are_listed(demo_client: TestClient) -> None:
    rid = seed_guide_edit()
    assert "Пояснения" not in demo_client.get(f"/p/demo/revisions/{rid}").text
    annotate(rid)
    other = seed_other_revision()
    r = demo_client.get(f"/p/demo/revisions/{rid}")
    block = re.search(r'<section[^>]*id="revision-annotations".*?</section>', r.text, re.S)
    assert block is not None, r.text
    assert "Пояснения" in block.group(0)
    assert "human:web" in block.group(0)
    assert "Вступление &lt;i&gt;короче&lt;/i&gt;" in block.group(0)
    assert "Зачем убрали пример?" in block.group(0)
    # пояснение одной ревизии не всплывает на странице соседней
    assert "Зачем убрали пример?" not in demo_client.get(f"/p/demo/revisions/{other}").text


def seed_other_revision() -> str:
    def run(s: Any, pid: ProjectId) -> str:
        doc = doc_service.get(s, pid, "guide")
        assert doc is not None and doc.row_id is not None
        doc_service.patch_section(
            s, project_id=pid, document_id=doc.row_id, anchor="intro", new_body="третий",
            author="human:editor",
        )  # fmt: skip
        return revision_service.list_for_project(s, pid, limit=1)[0].revision_id

    return str(with_db(run))


def test_large_diff_is_truncated(demo_client: TestClient) -> None:
    body = "\n".join(f"строка {i}" for i in range(2500))
    rid = seed_guide_edit(body)
    r = demo_client.get(f"/p/demo/revisions/{rid}")
    assert r.status_code == 200, r.text
    assert "+строка 1990" in r.text
    assert "+строка 2400" not in r.text
    assert f'href="/p/demo/revisions/{rid}?full=1"' in r.text
    full = demo_client.get(f"/p/demo/revisions/{rid}", params={"full": 1})
    assert "+строка 2400" in full.text
    assert "?full=1" not in full.text
