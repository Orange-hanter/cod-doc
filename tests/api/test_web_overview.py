"""WEB-014: overview aggregator on `/p/{slug}` (Ready / Plan progress / Recent).

Verifies:
- Ready-to-start block renders pending tasks (top-N) with a complete ✓ button.
- POST /p/{slug}/tasks/{id}/complete works under HTMX (row swap to done) and
  under form-post (303 redirect to overview, optional cookie-flash).
- Plan progress mini-bars render done/total per plan.
- Recent revisions block lists author + entity_kind#id (newest first).
- Empty / DB-not-initialised project doesn't crash; placeholder text shown.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import (
    DocumentStatus,
    DocumentType,
    Plan,
    PlanSection,
    Priority,
    TaskType,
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
from cod_doc.services import doc_service, projection_service, routine_service
from cod_doc.services import task_service as tasks
from tests._task_scope import sole_project_id

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def overview_client(tmp_path: Path, migrate_db):
    repo = tmp_path / "ov-demo"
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
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectRepository(session).add(
            ProjectEntity(slug="demo", title="Demo", root_path=str(repo), config={})
        )
        proj.created = now
        proj.updated = now
        session.flush()

        plan = PlanRepository(session).add(
            Plan(project_id=proj.row_id, scope="ov-bootstrap", principle="test-first")
        )
        plan.created = now
        plan.last_updated = now
        session.flush()

        section = PlanSectionRepository(session).add(
            PlanSection(
                plan_id=plan.row_id,
                letter="A",
                title="Section A",
                slug="section-a",
                position=0,
            )
        )
        session.flush()

        # 3 pending (ready) + 1 done so progress bar isn't 0%.
        for _ in range(3):
            tasks.create(
                session,
                project_id=proj.row_id,
                plan_id=plan.row_id,
                section_id=section.row_id,
                title=f"Pending task {_}",
                type=TaskType.FEATURE,
                priority=Priority.HIGH,
                author="human:dakh",
                id_prefix="OVR",
            )
        done_t = tasks.create(
            session,
            project_id=proj.row_id,
            plan_id=plan.row_id,
            section_id=section.row_id,
            title="Already done",
            type=TaskType.TEST,
            priority=Priority.LOW,
            author="human:dakh",
            id_prefix="OVR",
        )
        tasks.complete(
            session,
            task_id=done_t.task_id,
            author="human:dakh",
            project_id=sole_project_id(session),
        )

        doc = doc_service.create(
            session,
            project_id=proj.row_id,
            doc_key="docs/health",
            type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE,
            title="Health",
            owner="docs",
            author="human:dakh",
        )
        projection_service.export_document(session, doc.row_id, root_path=repo, author="human:test")
        routine_service.create(
            session,
            proj.row_id,
            name="doc_drift_daily",
            check_name="doc_drift",
            trigger="cron",
            cron="0 0 * * *",
            on_finding="comment_only",
        )
        routine_service.run_now(session, proj.row_id, "doc_drift_daily")
    engine.dispose()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield client, entry


# ── Read-side rendering ──────────────────────────────────────────────────


def test_overview_ready_block_visible(overview_client) -> None:
    client, entry = overview_client
    r = client.get(f"/p/{entry.name}")
    assert r.status_code == 200
    assert "Готовы к старту" in r.text
    # Each ready row is identifiable by task id.
    assert 'id="ready-OVR-001"' in r.text
    # Complete button is wired with HTMX and tells the server which view to answer
    assert 'hx-post="/p/demo/tasks/OVR-001/complete"' in r.text
    assert 'name="view" value="overview"' in r.text


def test_overview_plan_progress_visible(overview_client) -> None:
    client, entry = overview_client
    r = client.get(f"/p/{entry.name}")
    assert r.status_code == 200
    assert ">Планы<" in r.text
    # The seeded scope name + done/total.
    assert "ov-bootstrap" in r.text
    assert "1/4" in r.text
    # Ledger progress — 1 done out of 4 = 25%
    assert "l-progress-done" in r.text
    assert 'style="width: 25%"' in r.text


def test_overview_recent_revisions_visible(overview_client) -> None:
    client, entry = overview_client
    r = client.get(f"/p/{entry.name}")
    assert r.status_code == 200
    assert ">Последние правки<" in r.text
    # Author tag of the seeded revisions.
    assert "human:dakh" in r.text
    # task entities show up as "task#NN"
    assert "task#" in r.text


def test_overview_doc_drift_health_badge_visible(overview_client) -> None:
    client, entry = overview_client
    r = client.get(f"/p/{entry.name}")
    assert r.status_code == 200
    assert "Doc drift" in r.text
    assert 'href="/p/demo/routines#routine-doc_drift_daily"' in r.text
    assert "clean" in r.text
    assert "0 findings" in r.text


def test_overview_drift_plaque_is_a_single_link(overview_client) -> None:
    """WUI-014: вся плашка дрейфа — один <a> на drift_health.href, тон — из level."""
    import re

    client, entry = overview_client
    r = client.get(f"/p/{entry.name}")
    plaques = re.findall(r'<a class="l-ov-drift"[^>]*>.*?</a>', r.text, flags=re.S)
    assert len(plaques) == 1
    plaque = plaques[0]
    assert 'href="/p/demo/routines#routine-doc_drift_daily"' in plaque
    assert "l-tag-ok" in plaque  # success → ok
    assert "Doc drift" in plaque
    assert "0 findings" in plaque


def test_overview_is_on_ledger_kit(overview_client) -> None:
    """WUI-014: Overview — на ките Ledger, а не на карточках и таблице `grid`."""
    client, entry = overview_client
    r = client.get(f"/p/{entry.name}")
    assert "l-page-header" in r.text
    assert "l-ov-summary" in r.text
    assert "plan-progress-table" not in r.text
    assert "card-health" not in r.text
    # Чипы сводки ведут в список задач.
    assert 'href="/p/demo/tasks?status=in_progress"' in r.text
    assert 'href="/p/demo/tasks"' in r.text


def test_api_project_health_json(overview_client) -> None:
    client, entry = overview_client
    r = client.get(f"/api/projects/{entry.name}/health")
    assert r.status_code == 200
    body = r.json()
    assert body["project"] == "demo"
    assert body["status"] == "ok"
    assert body["db_available"] is True
    assert body["documents"]["total"] == 1
    assert body["documents"]["drift_problem_count"] == 0
    assert body["documents"]["drift_counts"]["in_sync"] == 1
    assert body["links"]["unresolved"] == 0
    assert body["routines"]["doc_drift"]["configured"] is True
    assert body["routines"]["doc_drift"]["last_run"]["status"] == "done"


def test_overview_empty_db_renders_placeholder(tmp_path: Path) -> None:
    """When `.cod-doc/state.db` is missing, overview shows a graceful note."""
    repo = tmp_path / "no-db"
    repo.mkdir()
    entry = ProjectEntry(name="bare", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get(f"/p/{entry.name}")
    assert r.status_code == 200
    # No agg blocks, no crash; instead — the empty-DB banner with init button.
    assert "База проекта не инициализирована" in r.text
    assert 'action="/p/bare/init"' in r.text
    assert "Initialize DB" in r.text
    assert "Готовы к старту" not in r.text
    assert "cod-doc project init bare" in r.text


def test_api_project_health_without_db(tmp_path: Path) -> None:
    repo = tmp_path / "no-db-api"
    repo.mkdir()
    entry = ProjectEntry(name="bare-api", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get(f"/api/projects/{entry.name}/health")
    assert r.status_code == 200
    body = r.json()
    assert body["project"] == "bare-api"
    assert body["status"] == "uninitialized"
    assert body["db_available"] is False
    assert body["documents"]["drift_problem_count"] is None


# ── POST /tasks/{id}/complete ─────────────────────────────────────────────


def test_complete_post_htmx_swaps_done_row(overview_client) -> None:
    client, entry = overview_client
    r = client.post(
        f"/p/{entry.name}/tasks/OVR-001/complete",
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert 'id="task-OVR-001"' in r.text
    assert "badge-done" in r.text
    # Persisted: GET tasks?status=done now includes OVR-001.
    r2 = client.get(f"/p/{entry.name}/tasks?status=done")
    assert "OVR-001" in r2.text


def test_complete_post_htmx_overview_swaps_same_ready_row(overview_client) -> None:
    """WUI-014: `view=overview` — ответ та же строка `ready-…`, уже со статусом done."""
    client, entry = overview_client
    r = client.post(
        f"/p/{entry.name}/tasks/OVR-001/complete",
        data={"view": "overview"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert 'id="ready-OVR-001"' in r.text
    assert 'id="task-OVR-001"' not in r.text
    assert "l-tag-ok" in r.text
    assert ">done<" in r.text
    # Закрытую задачу второй раз «закрыть» нечего — кнопки в строке нет.
    assert "</svg>Закрыть</button>" not in r.text


def test_complete_post_form_redirects_to_overview(overview_client) -> None:
    client, entry = overview_client
    r = client.post(
        f"/p/{entry.name}/tasks/OVR-002/complete",
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == f"/p/{entry.name}"


def test_complete_post_already_done_returns_info_alert(overview_client) -> None:
    client, entry = overview_client
    # OVR-004 is already done (seeded).
    r = client.post(
        f"/p/{entry.name}/tasks/OVR-004/complete",
        headers={"HX-Request": "true"},
    )
    # Service raises TaskAlreadyDoneError → row + info alert (200).
    assert r.status_code == 200
    assert "alert-info" in r.text
    assert "already done" in r.text


def test_complete_post_unknown_task_404(overview_client) -> None:
    client, entry = overview_client
    r = client.post(
        f"/p/{entry.name}/tasks/UNKNOWN-999/complete",
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 404
    assert "alert-error" in r.text  # via WebError handler


# ── ADO-155: черновик импорта MASTER.md ──────────────────────────────────


def _scan_draft(client, entry, monkeypatch):  # type: ignore[no-untyped-def]
    from cod_doc.services import ai_generate

    def fake(files, *, cfg, intent=""):  # type: ignore[no-untyped-def]
        draft = ai_generate.MasterDraft(
            master_md="# Proposed\n",
            coverage_tasks=[ai_generate.TaskDraft(title="Cover X", section_letter="A")],
            files_seen=["README.md", "docs/a.md"],
        )
        return draft, ai_generate.GenerationMeta(model="test/model")

    monkeypatch.setattr(ai_generate, "generate_master_from_folder", fake)
    return client.post(f"/p/{entry.name}/import_master/scan", data={"intent": "x"})


def test_master_draft_is_safe_by_default(overview_client, monkeypatch) -> None:
    """ADO-155: перезапись снята, список файлов свёрнут, план — select из планов проекта."""
    import re

    client, entry = overview_client
    r = _scan_draft(client, entry, monkeypatch)
    assert r.status_code == 200
    overwrite = re.search(r'<input[^>]*name="write_master"[^>]*>', r.text)
    assert overwrite is not None
    assert "checked" not in overwrite.group(0)
    files = re.search(r"<details[^>]*>(?=\s*<summary><strong>Files scanned)", r.text)
    assert files is not None
    assert " open" not in files.group(0)
    assert "(2)" in r.text
    select = re.search(r'<select name="plan_scope">(.*?)</select>', r.text, re.S)
    assert select is not None
    assert '<option value="">— не создавать задачи —</option>' in select.group(1)
    assert '<option value="ov-bootstrap">ov-bootstrap</option>' in select.group(1)
    assert 'type="text" name="plan_scope"' not in r.text


def test_overview_import_block_explains_proposal(overview_client) -> None:
    client, entry = overview_client
    r = client.get(f"/p/{entry.name}")
    assert "Предложить MASTER.md" in r.text
    assert 'hx-disabled-elt="find button"' in r.text
    assert 'hx-indicator="#master-scan-indicator"' in r.text
    assert "сканирую…" in r.text
    assert "Текущий MASTER.md" in r.text


# ── ADO-112: MASTER-превью не показывает YAML-frontmatter ────────────────


def test_master_preview_hides_yaml_frontmatter(tmp_path: Path, migrate_db) -> None:
    """MASTER.md читается с диска сырым — frontmatter обязан срезаться.

    Тела документов из БД сюда не попадают: их frontmatter разбирает
    import_service, и ведущий `---` там — законная горизонтальная черта.
    """
    repo = tmp_path / "fm-demo"
    (repo / ".cod-doc").mkdir(parents=True)
    migrate_db(repo / ".cod-doc" / "state.db")

    entry = ProjectEntry(name="fmdemo", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)
    Project(entry).init()

    (repo / "MASTER.md").write_text(
        "---\ntype: master\nstatus: active\n---\n\n# Заголовок\n\nТело документа.\n",
        encoding="utf-8",
    )

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get("/p/fmdemo")

    assert r.status_code == 200
    assert "type: master" not in r.text, "YAML уехал в превью как проза"
    assert "status: active" not in r.text
    assert "Тело документа." in r.text
    assert "Заголовок" in r.text


# ── ADO-109 / ADO-107 / ADO-152: ссылки, бейджи и подписи ────────────────


def test_master_links_use_doc_key_not_filename(tmp_path: Path, migrate_db) -> None:  # type: ignore[no-untyped-def]
    """ADO-109: href строился из имени файла, а страница ищет по doc_key → 404."""
    repo = tmp_path / "mk-demo"
    (repo / ".cod-doc").mkdir(parents=True)
    db_path = repo / ".cod-doc" / "state.db"
    migrate_db(db_path)

    entry = ProjectEntry(name="mkdemo", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)
    Project(entry).init()

    long_body = "# MASTER\n\n" + "\n\n".join(f"строка {i}" for i in range(200))
    (repo / "MASTER.md").write_text(long_body, encoding="utf-8")

    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectRepository(session).add(
            ProjectEntity(slug="mkdemo", title="Demo", root_path=str(repo), config={})
        )
        proj.created = now
        proj.updated = now
        session.flush()
        from cod_doc.domain.entities import DocumentStatus, DocumentType
        from cod_doc.services import doc_service

        doc_service.create(
            session,
            project_id=proj.row_id,
            doc_key="docs/system/MASTER",
            type=DocumentType.CAPABILITY,
            status=DocumentStatus.ACTIVE,
            title="MASTER",
            path="MASTER.md",
            author="human:test",
            owner="cod-doc core",
        )
    engine.dispose()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get("/p/mkdemo")
        assert r.status_code == 200
        assert "/docs/docs/system/MASTER" in r.text, "ссылка не использует doc_key"
        assert "/docs/MASTER.md" not in r.text, "остался href по имени файла"

        # И ссылка действительно ведёт на живую страницу, а не в 404.
        follow = client.get("/p/mkdemo/docs/docs/system/MASTER")
        assert follow.status_code == 200


def test_master_links_hidden_when_document_not_imported(tmp_path: Path, migrate_db) -> None:  # type: ignore[no-untyped-def]
    """Файл на диске есть, в БД нет — вместо битой ссылки честный текст."""
    repo = tmp_path / "nomk-demo"
    (repo / ".cod-doc").mkdir(parents=True)
    migrate_db(repo / ".cod-doc" / "state.db")

    entry = ProjectEntry(name="nomkdemo", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)
    Project(entry).init()
    (repo / "MASTER.md").write_text("# MASTER\n\nтело\n", encoding="utf-8")

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get("/p/nomkdemo")

    assert r.status_code == 200
    assert "/docs/MASTER.md" not in r.text
    assert "не импортирован" in r.text


def test_plan_progress_status_is_a_badge(overview_client) -> None:
    """ADO-107: статус плана — цветной бейдж, не голый текст."""
    client, entry = overview_client
    r = client.get(f"/p/{entry.name}")
    assert "l-tag" in r.text
    assert "l-group-title" in r.text


def test_ready_row_button_says_what_it_does(overview_client) -> None:
    """ADO-152: по пиктограмме было не понять действие, а скринридер читал «галочка»."""
    client, entry = overview_client
    r = client.get(f"/p/{entry.name}")
    assert "</svg>Закрыть</button>" in r.text, "у кнопки нет видимой подписи"
    assert "aria-label=" in r.text, "у кнопки нет доступного имени"
    assert 'title="Mark done"' not in r.text, "остался прежний невидимый title"


@pytest.mark.parametrize(
    "referer",
    [
        "https://evil.example/phish",
        "//evil.example/phish",
        "/\\evil.example/phish",
        "javascript:alert(1)",
        "http://testserver.evil.example/p/x",
    ],
)
def test_complete_post_ignores_foreign_referer(overview_client, referer: str) -> None:
    """CWE-601: Referer чужого сайта не становится целью редиректа."""
    client, entry = overview_client
    r = client.post(
        f"/p/{entry.name}/tasks/OVR-002/complete",
        headers={"Referer": referer},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == f"/p/{entry.name}"


@pytest.mark.parametrize(
    ("referer", "expected"),
    [
        ("http://testserver/p/demo/plans/x?tab=a", "/p/demo/plans/x?tab=a"),
        ("/p/demo/tasks", "/p/demo/tasks"),
    ],
)
def test_complete_post_returns_to_same_site_referer(
    overview_client, referer: str, expected: str
) -> None:
    """WEB-014b: возврат туда, откуда пришли, — но только в пределах сайта."""
    client, entry = overview_client
    r = client.post(
        f"/p/{entry.name}/tasks/OVR-002/complete",
        headers={"Referer": referer},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == expected


def test_complete_post_integrity_error_log_has_no_sql_or_params(
    overview_client, monkeypatch, caplog
) -> None:
    """WARNING-лог несёт тип и ограничение, а не текст запроса и параметры."""
    import logging

    from sqlalchemy.exc import IntegrityError

    def boom(*_a: object, **_kw: object) -> None:
        raise IntegrityError(
            "INSERT INTO secret_table",
            {"p": "secret-param"},
            Exception("UNIQUE constraint failed: task.x"),
        )

    monkeypatch.setattr(tasks, "complete", boom)
    client, entry = overview_client
    with caplog.at_level(logging.WARNING, logger="cod_doc.api"):
        client.post(f"/p/{entry.name}/tasks/OVR-002/complete", headers={"HX-Request": "true"})
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings
    for record in warnings:
        text = record.getMessage()
        assert "secret" not in text
        assert record.exc_info is None
    assert any("UNIQUE constraint failed: task.x" in r.getMessage() for r in warnings)


def test_complete_post_flash_cookies_are_httponly_lax(overview_client, monkeypatch) -> None:
    """Flash читает только сервер: HttpOnly и SameSite=Lax, Secure — только на https."""
    from sqlalchemy.exc import IntegrityError

    def boom(*_a: object, **_kw: object) -> None:
        raise IntegrityError("INSERT", {}, Exception("x"))

    monkeypatch.setattr(tasks, "complete", boom)
    client, entry = overview_client
    r = client.post(f"/p/{entry.name}/tasks/OVR-002/complete", follow_redirects=False)
    cookies = [v for k, v in r.headers.multi_items() if k == "set-cookie"]
    assert {c.split("=", 1)[0] for c in cookies} == {"flash_severity", "flash_message"}
    for cookie in cookies:
        attrs = cookie.lower()
        assert "httponly" in attrs
        assert "samesite=lax" in attrs
        assert "secure" not in attrs.replace("samesite", "")


def test_complete_post_integrity_error_text_stays_server_side(overview_client, monkeypatch) -> None:
    """str() от IntegrityError несёт SQL и параметры — в баннер идёт общий текст."""
    from sqlalchemy.exc import IntegrityError

    def boom(*_a: object, **_kw: object) -> None:
        raise IntegrityError("INSERT INTO secret_table", {"p": "secret-param"}, Exception("x"))

    monkeypatch.setattr(tasks, "complete", boom)
    client, entry = overview_client
    r = client.post(
        f"/p/{entry.name}/tasks/OVR-002/complete",
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert "Не удалось сохранить изменения." in r.text
    assert "secret_table" not in r.text
    assert "secret-param" not in r.text

    r = client.post(f"/p/{entry.name}/tasks/OVR-002/complete", follow_redirects=False)
    flash = r.cookies.get("flash_message") or ""
    assert flash
    assert "secret" not in flash
