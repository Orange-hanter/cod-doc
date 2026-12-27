"""WEB-010: tasks list page through TaskService over the embedded sqlite DB."""

from __future__ import annotations

import re
import sqlite3
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cod_doc.api.web.pages.tasks import BOARD_PAGE_ROWS, BOARD_VISIBLE_ROWS
from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import (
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
from cod_doc.infra.repositories import (
    PlanRepository,
    PlanSectionRepository,
    ProjectRepository,
)
from cod_doc.services import task_service as tasks
from cod_doc.services.project_lookup import require_project_id
from tests._task_scope import add_plan, sole_project_id


@pytest.fixture
def tasks_client(tmp_path: Path, migrate_db):
    repo = tmp_path / "demo-tasks"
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
            Plan(project_id=saved_row_id(proj), scope="auth-bootstrap", principle="test-first")
        )
        plan.created = now
        plan.last_updated = now
        session.flush()

        section = PlanSectionRepository(session).add(
            PlanSection(
                plan_id=saved_row_id(plan),
                letter="A",
                title="Test Coverage",
                slug="test-coverage",
                position=0,
            )
        )
        session.flush()

        # Three tasks: one pending, one in-progress, one done.
        tasks.create(
            session,
            project_id=saved_row_id(proj),
            plan_id=plan.row_id,
            section_id=section.row_id,
            title="Test: getMyAgency returns profile",
            type=TaskType.TEST,
            priority=Priority.HIGH,
            author="human:dakh",
            id_prefix="AUTH",
        )
        t2 = tasks.create(
            session,
            project_id=saved_row_id(proj),
            plan_id=plan.row_id,
            section_id=section.row_id,
            title="Implement: account deactivation flow",
            type=TaskType.FEATURE,
            priority=Priority.CRITICAL,
            author="human:dakh",
            id_prefix="AUTH",
        )
        t3 = tasks.create(
            session,
            project_id=saved_row_id(proj),
            plan_id=plan.row_id,
            section_id=section.row_id,
            title="Refactor: token rotation",
            type=TaskType.REFACTOR,
            priority=Priority.LOW,
            author="human:dakh",
            id_prefix="AUTH",
        )
        tasks.update_status(
            session,
            task_id=t2.task_id,
            new_status=TaskStatus.IN_PROGRESS,
            author="human:dakh",
            via_checkout=True,
            project_id=sole_project_id(session),
        )
        tasks.complete(
            session, task_id=t3.task_id, author="human:dakh", project_id=sole_project_id(session)
        )
    engine.dispose()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield client, entry


def test_tasks_list_renders_all(tasks_client) -> None:
    """`?closed=1` shows every task on the kanban board (TSR-019)."""
    client, entry = tasks_client
    r = client.get(f"/p/{entry.name}/tasks?closed=1")
    assert r.status_code == 200
    # All three tasks present, each as a kanban card with anchor id.
    assert 'id="card-AUTH-001"' in r.text
    assert 'id="card-AUTH-002"' in r.text
    assert 'id="card-AUTH-003"' in r.text
    assert "Implement: account deactivation flow" in r.text
    # Status groups rendered (status = group), WUI-013.
    assert 'data-status-group="todo"' in r.text
    assert 'data-status-group="in_progress"' in r.text
    assert 'data-status-group="done"' in r.text
    # Пустые группы не рендерятся.
    assert 'data-status-group="blocked"' not in r.text
    # Row carries a status tag; ADO-156: он собирается из хранимого канона.
    assert 'l-tag-neutral">todo<' in r.text
    assert 'l-tag-signal">in_progress<' in r.text
    assert 'l-tag-ok">done<' in r.text
    # tab strip: Tasks active
    assert 'class="active" href="/p/demo/tasks"' in r.text
    # count footer
    assert "Показано 3 из 3" in r.text


def test_tasks_list_done_column_collapsed_by_default(tasks_client) -> None:
    """Shown Done/Cancelled lanes are pre-collapsed so the eye lands on open work."""
    client, entry = tasks_client
    r = client.get(f"/p/{entry.name}/tasks?closed=1")
    assert r.status_code == 200

    # Find the Done column markup and confirm it has no `open` attribute.
    # Other columns with tasks should be open.
    done_block = re.search(
        r'<details class="l-group[^"]*"([^>]*data-status-group="done"[^>]*)>', r.text
    )
    assert done_block is not None, "Done column must render"
    assert "open" not in done_block.group(1), "Done column should be collapsed by default"

    in_progress_block = re.search(
        r'<details class="l-group[^"]*"([^>]*data-status-group="in_progress"[^>]*)>', r.text
    )
    assert in_progress_block is not None
    assert "open" in in_progress_block.group(1), "Non-empty active lane should start open"


def test_tasks_list_status_highlights_column(tasks_client) -> None:
    """`?status=done` highlights the Done column but keeps every task visible."""
    client, entry = tasks_client
    r = client.get(f"/p/{entry.name}/tasks?status=done")
    assert r.status_code == 200
    # Highlight applied to the Done group.
    assert re.search(
        r'<details class="l-group l-group-highlighted"[^>]*data-status-group="done"', r.text
    )
    # Other tasks are still on the board (kanban shows everything).
    assert 'id="card-AUTH-001"' in r.text
    assert 'id="card-AUTH-003"' in r.text


def test_tasks_list_status_in_progress_highlights_column(tasks_client) -> None:

    client, entry = tasks_client
    r = client.get(f"/p/{entry.name}/tasks?status=in-progress")
    assert r.status_code == 200
    assert re.search(
        r'<details class="l-group l-group-highlighted"[^>]*data-status-group="in_progress"',
        r.text,
    )
    assert 'id="card-AUTH-002"' in r.text


def test_tasks_list_plan_filter(tasks_client) -> None:
    """`?plan=<scope>` restricts the board to one plan; unknown plan → empty."""
    client, entry = tasks_client
    # All three demo tasks belong to plan `auth-bootstrap` — they remain visible.
    r = client.get(f"/p/{entry.name}/tasks?plan=auth-bootstrap")
    assert r.status_code == 200
    assert "l-filter-active" in r.text
    assert 'id="card-AUTH-001"' in r.text
    # Unknown plan → no tasks shown.
    r2 = client.get(f"/p/{entry.name}/tasks?plan=does-not-exist")
    assert r2.status_code == 200
    assert "AUTH-001" not in r2.text


def test_tasks_list_chains_view(tasks_client) -> None:
    """`?view=chains` renders the dependency-graph layout per plan."""
    client, entry = tasks_client
    r = client.get(f"/p/{entry.name}/tasks?view=chains&closed=1")
    assert r.status_code == 200
    # View toggle present and chains tab active.
    assert "tasks-view-toggle" in r.text
    assert "tasks-view-btn-active" in r.text
    # Chain section for the demo plan rendered.
    assert 'id="chain-auth-bootstrap"' in r.text
    assert "chain-lane" in r.text
    # All tasks are nodes on the chain board.
    assert 'id="card-AUTH-001"' in r.text
    assert 'id="card-AUTH-002"' in r.text
    assert 'id="card-AUTH-003"' in r.text
    # With no dependency edges set, the "no edges" notice is shown.
    assert "нет зависимостей" in r.text


def test_tasks_list_invalid_status_warns(tasks_client) -> None:
    client, entry = tasks_client
    r = client.get(f"/p/{entry.name}/tasks?status=garbage&view=all&closed=1")
    assert r.status_code == 200
    assert "Неизвестное значение status" in r.text
    # falls back to the requested view — `view=all` shows every task.
    assert "AUTH-001" in r.text
    assert "AUTH-002" in r.text
    assert "AUTH-003" in r.text


def test_tasks_list_warns_when_db_absent(tmp_path: Path) -> None:
    repo = tmp_path / "no-db-tasks"
    repo.mkdir()
    entry = ProjectEntry(name="bare", path=str(repo))

    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get(f"/p/{entry.name}/tasks")
    assert r.status_code == 200
    assert "DB-проект не инициализирован" in r.text


def test_tasks_list_404_unknown_project(tasks_client) -> None:
    client, _ = tasks_client
    r = client.get("/p/nope/tasks")
    assert r.status_code == 404


# ── WEB-011: HTMX inline status update ──────────────────────────────────────


def test_status_post_htmx_returns_row_fragment(tasks_client) -> None:
    client, entry = tasks_client
    r = client.post(
        f"/p/{entry.name}/tasks/AUTH-001/status",
        data={"status": "in-progress"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    # Row id present, swap-friendly
    assert 'id="task-AUTH-001"' in r.text
    # ADO-156: легаси-написание в форме принято (см. data= выше), но
    # отрисовано канонически — записан в БД именно канон.
    assert "badge-in_progress" in r.text
    assert '<option value="in_progress" selected>' in r.text
    # No row-error span when success
    assert "row-error" not in r.text


def test_status_post_form_redirects_back_to_list(tasks_client) -> None:
    client, entry = tasks_client
    r = client.post(
        f"/p/{entry.name}/tasks/AUTH-001/status",
        data={"status": "in-progress"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == f"/p/{entry.name}/tasks"


def test_status_post_no_op_same_status(tasks_client) -> None:
    """Posting the same status as current → service no-op, returns row unchanged."""
    client, entry = tasks_client
    r = client.post(
        f"/p/{entry.name}/tasks/AUTH-001/status",
        data={"status": "pending"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    # `pending` на входе = тот же бакет, что уже стоит: сервис ничего не пишет,
    # а бейдж показывает хранимое каноническое написание.
    assert "badge-todo" in r.text


def test_status_post_unknown_task_404(tasks_client) -> None:
    client, entry = tasks_client
    r = client.post(
        f"/p/{entry.name}/tasks/NO-999/status",
        data={"status": "done"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 404


def test_status_post_invalid_status_value_400(tasks_client) -> None:
    client, entry = tasks_client
    r = client.post(
        f"/p/{entry.name}/tasks/AUTH-001/status",
        data={"status": "garbage"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 400


def test_status_post_404_unknown_project(tasks_client) -> None:
    client, _ = tasks_client
    r = client.post(
        "/p/nope/tasks/AUTH-001/status",
        data={"status": "done"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 404


def test_status_post_404_db_absent(tmp_path: Path) -> None:
    repo = tmp_path / "no-db-post"
    repo.mkdir()
    entry = ProjectEntry(name="bare", path=str(repo))

    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.post(
            f"/p/{entry.name}/tasks/X-001/status",
            data={"status": "done"},
            headers={"HX-Request": "true"},
        )
    assert r.status_code == 404


def test_status_post_persists_change(tasks_client) -> None:
    """After a HTMX post, GET /tasks shows the updated status."""
    client, entry = tasks_client
    client.post(
        f"/p/{entry.name}/tasks/AUTH-002/status",
        data={"status": "done"},
        headers={"HX-Request": "true"},
    )
    r = client.get(f"/p/{entry.name}/tasks?status=done")
    assert r.status_code == 200
    assert "AUTH-002" in r.text  # now also done
    assert "AUTH-003" in r.text  # was already done


def _task_row(entry: ProjectEntry, task_id: str) -> tuple[str, str | None]:
    with sqlite3.connect(f"{entry.path}/.cod-doc/state.db") as conn:
        return conn.execute(
            "SELECT status, completed_at FROM task WHERE task_id = ?", (task_id,)
        ).fetchone()


def _events(entry: ProjectEntry, task_id: str) -> list[str]:
    with sqlite3.connect(f"{entry.path}/.cod-doc/state.db") as conn:
        rows = conn.execute(
            "SELECT kind FROM activity_event WHERE scope_id = ? ORDER BY row_id", (task_id,)
        )
        return [kind for (kind,) in rows]


def _post_status(client: TestClient, task_id: str, status: str) -> str:
    r = client.post(
        f"/p/demo/tasks/{task_id}/status",
        data={"status": status},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    return r.text


def test_status_done_from_todo_is_refused_as_in_cli(tasks_client) -> None:
    """WRK-011: список статусов не прыгает через таблицу переходов."""
    client, entry = tasks_client
    before = _events(entry, "AUTH-001")

    body = _post_status(client, "AUTH-001", "done")

    assert "alert-error" in body
    assert "only these are allowed" in body
    assert '<option value="todo" selected>' in body
    assert _task_row(entry, "AUTH-001") == ("todo", None)
    assert _events(entry, "AUTH-001") == before


def test_status_refuses_other_forbidden_jumps(tasks_client) -> None:
    client, entry = tasks_client
    assert "only these are allowed" in _post_status(client, "AUTH-001", "in_review")
    assert _task_row(entry, "AUTH-001") == ("todo", None)


def test_status_done_records_completion(tasks_client) -> None:
    """WRK-011: закрытие из списка ставит дату и пишет ``task.completed``."""
    client, entry = tasks_client
    body = _post_status(client, "AUTH-002", "done")

    assert "alert-" not in body
    status, completed_at = _task_row(entry, "AUTH-002")
    assert status == "done"
    assert completed_at
    assert _events(entry, "AUTH-002")[-1] == "task.completed"


def _post_block(client: TestClient, **fields: str) -> str:
    r = client.post(
        "/p/demo/tasks/AUTH-001/status",
        data={"status": "blocked", "view": "detail", **fields},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    return r.text


def test_blocked_from_the_card_asks_for_the_cause(tasks_client) -> None:
    """WRK-004: выбор blocked раскрывает форму, а не переводит задачу молча."""
    client, entry = tasks_client
    asked = _post_block(client)
    assert 'name="waiting_for"' in asked
    assert "task-block-error" not in asked
    assert _task_row(entry, "AUTH-001") == ("todo", None)

    refused = _post_block(client, blocked_by="AUTH-404", reason="нужен <b>API</b>")
    assert "AUTH-404 не найдена" in refused
    nobody = _post_block(client, reason="нужен API")
    assert "Укажите задачу или человека" in nobody
    assert "blocked_by)" not in nobody  # имён полей сервиса на экране нет
    assert "нужен &lt;b&gt;API&lt;/b&gt;" in refused  # введённое не теряется
    assert _task_row(entry, "AUTH-001") == ("todo", None)

    blocked = _post_block(client, blocked_by="AUTH-002", waiting_for="Данил", reason="нужен API")
    assert 'name="waiting_for"' not in blocked
    assert _task_row(entry, "AUTH-001")[0] == "blocked"
    page = client.get("/p/demo/tasks/AUTH-001").text
    assert "Ждём: Данил — нужен API" in page
    assert '<a href="/p/demo/tasks/AUTH-002" data-peek>AUTH-002</a>' in page


def test_blocked_from_the_table_names_what_is_missing(tasks_client) -> None:
    client, entry = tasks_client
    body = _post_status(client, "AUTH-001", "blocked")
    assert "alert-error" in body
    assert "Укажите задачу или человека" in body
    assert _task_row(entry, "AUTH-001") == ("todo", None)


@pytest.mark.parametrize(("was", "wanted"), [("done", "blocked"), ("cancelled", "in_progress")])
def test_closed_task_does_not_jump_in_web(tasks_client, was: str, wanted: str) -> None:
    client, entry = tasks_client
    with sqlite3.connect(f"{entry.path}/.cod-doc/state.db") as conn:
        conn.execute("UPDATE task SET status = ? WHERE task_id = 'AUTH-001'", (was,))
    assert "only these are allowed" in _post_status(client, "AUTH-001", wanted)
    assert _task_row(entry, "AUTH-001")[0] == was


def test_status_done_is_refused_while_blocker_is_open(tasks_client) -> None:
    client, entry = tasks_client
    engine = make_engine(f"sqlite:///{entry.path}/.cod-doc/state.db")
    with transactional(make_session_factory(engine)) as session:
        tasks.add_dependency(
            session,
            project_id=sole_project_id(session),
            task_id="AUTH-002",
            blocker_task_id="AUTH-001",
            note="сначала тест",
            author="human:dakh",
        )
    engine.dispose()

    body = _post_status(client, "AUTH-002", "done")

    assert "alert-warning" in body
    assert "AUTH-001" in body
    assert _task_row(entry, "AUTH-002") == ("in_progress", None)


# ── ADO-156: счётчики в шапке цепочек и словарь статусов в форме ─────────────


def test_chains_header_counts_done_tasks(tasks_client) -> None:
    """Шапка цепочки несёт счётчик `done`, а `Ready` подписан как «к старту».

    Без счётчика закрытых единственным числом со смыслом статуса в строке был
    `Ready: 0`, и на полностью закрытом плане он читался как «план не закрыт».
    """
    client, entry = tasks_client
    body = client.get(f"/p/{entry.name}/tasks?view=chains").text
    # Одна из трёх задач фикстуры закрыта.
    assert "chain-count-done" in body
    assert "<strong>1</strong> done" in body
    # Готова к старту одна — задача в `todo` без пререквизитов. ADO-078:
    # критерий тот же, что у view `ready_tasks`; задача в `in_progress` уже
    # начата и к старту не готова (прежний предикат «не done» считал обе).
    assert "Ready to start: <strong>1</strong>" in body
    # Голого «Ready:» на странице не осталось — метка врала о смысле числа.
    assert "Ready:" not in body


def test_status_select_offers_no_legacy_spelling(tasks_client) -> None:
    """HTMX-фрагмент строки предлагает канонические семь, без `pending`."""
    client, entry = tasks_client
    # Задача в каноническом статусе: легаси-пункту взяться в списке неоткуда.
    r = client.post(
        f"/p/{entry.name}/tasks/AUTH-002/status",
        data={"status": "done"},
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert '<option value="done" selected>' in r.text
    assert '<option value="todo"' in r.text
    assert '<option value="pending"' not in r.text
    assert '<option value="in-progress"' not in r.text


# ── Вложенность ссылок в карточке цепочки ───────────────────────────────────


class _AnchorNesting(HTMLParser):
    """Ищет `<a>` внутри `<a>`: парсер браузера такую пару не сохраняет.

    По adoption agency внешняя ссылка закрывается на первой внутренней, и всё,
    что шло после чипа, становится соседом пустого огрызка. В тексте ответа
    ошибка видна только как вложенность — DOM её уже «починил».
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.nested: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        if self.depth:
            self.nested.append(dict(attrs))
        self.depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.depth:
            self.depth -= 1


def test_chain_cards_have_no_nested_anchors(tasks_client) -> None:
    """Карточка цепочки с чипами ↑/↓ не вкладывает одну ссылку в другую.

    Карточка была `<a>`, а чипы пререквизитов и зависимостей внутри неё —
    тоже `<a>`. Браузер закрывал внешнюю ссылку на первом чипе: в ленте
    оставался пустой прямоугольник `chain-card`, а тело, мета и чипы
    вываливались соседями в `.chain-lane-body` — без рамки, без приоритетной
    полосы и без клика по карточке.
    """
    client, entry = tasks_client

    # Фикстура идёт без рёбер; чипы появляются только у связанных задач.
    db_path = Path(entry.path) / ".cod-doc" / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        anchor_task = tasks.get(
            session, task_id="AUTH-001", project_id=require_project_id(session, entry.name)
        )
        assert anchor_task is not None
        tasks.create(
            session,
            project_id=anchor_task.project_id,
            plan_id=anchor_task.plan_id,
            section_id=anchor_task.section_id,
            title="Implement: follow-up blocked by AUTH-001",
            type=TaskType.FEATURE,
            priority=Priority.MEDIUM,
            author="human:dakh",
            id_prefix="AUTH",
            blocked_by=["AUTH-001"],
        )
    engine.dispose()

    body = client.get(f"/p/{entry.name}/tasks?view=chains").text
    # Ребро действительно доехало до разметки — иначе тест зеленел бы впустую.
    assert "chain-card-prereqs" in body
    assert "chain-card-deps" in body

    parser = _AnchorNesting()
    parser.feed(body)
    assert parser.nested == [], f"вложенные <a>: {parser.nested}"


# ── WUI-013: доска не рендерит бакет целиком ────────────────────────────────

_ROW = re.compile(r'<article class="l-row"[^>]*\bid="card-([^"]+)"')


def _seed_todo(entry: ProjectEntry, extra: int, other_plan: int = 0) -> None:
    """Довести `todo` до `1 + extra` задач в auth-bootstrap и `other_plan` — в плане `side`."""
    db_path = Path(entry.path) / ".cod-doc" / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    with transactional(make_session_factory(engine)) as session:
        anchor = tasks.get(
            session, task_id="AUTH-001", project_id=require_project_id(session, entry.name)
        )
        assert anchor is not None
        side_plan_id = side_section_id = None
        if other_plan:
            side = PlanRepository(session).add(
                Plan(project_id=anchor.project_id, scope="side", principle="x")
            )
            session.flush()
            side_plan_id = saved_row_id(side)
            side_section = PlanSectionRepository(session).add(
                PlanSection(plan_id=side_plan_id, letter="S", title="Side", slug="side", position=0)
            )
            session.flush()
            side_section_id = side_section.row_id
        for i in range(extra):
            tasks.create(
                session,
                project_id=anchor.project_id,
                plan_id=anchor.plan_id,
                section_id=anchor.section_id,
                title=f"Bulk task {i}",
                type=TaskType.FEATURE,
                priority=Priority.MEDIUM,
                author="human:dakh",
                id_prefix="AUTH",
            )
        for i in range(other_plan):
            tasks.create(
                session,
                project_id=anchor.project_id,
                plan_id=side_plan_id,
                section_id=side_section_id,
                title=f"Side task {i}",
                type=TaskType.FEATURE,
                priority=Priority.MEDIUM,
                author="human:dakh",
                id_prefix="SIDE",
            )
    engine.dispose()


def _group_block(html: str, key: str) -> str:
    start = html.index(f'data-status-group="{key}"')
    end = html.find("</details>", start)
    return html[start:end]


def test_board_renders_only_first_rows_of_big_group(tasks_client) -> None:
    """В бакете 60 задач: страница несёт 25 строк и кнопку «Показать ещё 35 из 60»."""
    client, entry = tasks_client
    _seed_todo(entry, extra=59)
    body = client.get(f"/p/{entry.name}/tasks").text
    todo = _group_block(body, "todo")
    assert len(_ROW.findall(todo)) == BOARD_VISIBLE_ROWS == 25
    assert "Показать ещё 35 из 60" in todo
    assert "/tasks/rows?group=todo&amp;offset=25" in todo
    assert 'hx-swap="outerHTML"' in todo
    # Счётчик группы — полный размер бакета, а не число отрендеренных строк.
    assert '<span class="l-group-count" data-filter-count>60</span>' in todo
    # TSR-019: закрытая AUTH-003 по умолчанию скрыта и в счёт не входит.
    assert "Показано 26 из 61" in body


def test_board_rows_endpoint_continues_page_order(tasks_client) -> None:
    """`/tasks/rows` продолжает очередь страницы: те же порядок и сортировка."""
    client, entry = tasks_client
    _seed_todo(entry, extra=59)
    base = f"/p/{entry.name}/tasks"
    page_ids = _ROW.findall(_group_block(client.get(f"{base}?sort=id").text, "todo"))
    rest = client.get(f"{base}/rows?group=todo&offset=25&sort=id")
    assert rest.status_code == 200
    rest_ids = _ROW.findall(rest.text)
    assert len(page_ids) == 25
    assert [*page_ids, *rest_ids] == [f"AUTH-{n:03d}" for n in range(1, 63) if n not in (2, 3)]
    assert "l-more-btn" not in rest.text  # всё догружено

    # offset=0 забирает весь бакет разом (60 < BOARD_PAGE_ROWS): кнопки нет.
    first = client.get(f"{base}/rows?group=todo&offset=0&sort=id")
    assert len(_ROW.findall(first.text)) == 60
    assert "Показать ещё" not in first.text


def test_board_rows_endpoint_pages_by_page_size(tasks_client) -> None:
    client, entry = tasks_client
    _seed_todo(entry, extra=BOARD_PAGE_ROWS + 29)  # todo = PAGE + 30
    r = client.get(f"/p/{entry.name}/tasks/rows?group=todo&offset=0&sort=id&dir=desc")
    assert len(_ROW.findall(r.text)) == BOARD_PAGE_ROWS
    assert f"/tasks/rows?group=todo&amp;offset={BOARD_PAGE_ROWS}" in r.text
    assert "sort=id&amp;dir=desc" in r.text
    assert f"Показать ещё 30 из {BOARD_PAGE_ROWS + 30}" in r.text
    # offset < 0 приводится к 0.
    neg = client.get(f"/p/{entry.name}/tasks/rows?group=todo&offset=-5&sort=id&dir=desc")
    assert _ROW.findall(neg.text) == _ROW.findall(r.text)


def test_board_rows_endpoint_respects_plan_filter(tasks_client) -> None:
    client, entry = tasks_client
    _seed_todo(entry, extra=30, other_plan=3)
    base = f"/p/{entry.name}/tasks/rows?group=todo&offset=0"
    side = _ROW.findall(client.get(f"{base}&plan=side").text)
    assert len(side) == 3
    assert all(i.startswith("SIDE") for i in side)
    main = _ROW.findall(client.get(f"{base}&plan=auth-bootstrap").text)
    assert len(main) == 31
    assert not any(i.startswith("SIDE") for i in main)
    # Кнопка страницы с фильтром плана переносит его в догрузку.
    page = client.get(f"/p/{entry.name}/tasks?plan=auth-bootstrap").text
    assert "Показать ещё 6 из 31" in page
    assert "plan=auth-bootstrap" in _group_block(page, "todo")


def test_board_rows_endpoint_unknown_group_404(tasks_client) -> None:
    client, entry = tasks_client
    assert client.get(f"/p/{entry.name}/tasks/rows?group=nope").status_code == 404
    assert client.get("/p/nope/tasks/rows?group=todo").status_code == 404


# ── TSR-019: закрытое скрыто по умолчанию, `?closed=1` его показывает ────────

_SHOW_CLOSED = re.compile(r'<a class="list-check" href="([^"]*)">Показать (\d+) закрытых</a>')
_HIDE_CLOSED = re.compile(r'<a class="list-check" href="([^"]*)">Скрыть закрытые</a>')


def test_board_hides_closed_by_default(tasks_client) -> None:
    client, entry = tasks_client
    body = client.get(f"/p/{entry.name}/tasks").text
    assert 'data-status-group="done"' not in body
    assert 'id="card-AUTH-003"' not in body
    assert 'id="card-AUTH-001"' in body
    assert "Показано 2 из 2" in body
    # Шапка — только открытые; закрытые — отдельным «закрыто X из Y».
    assert "2 открытых задач · закрыто 1 из 3" in body
    assert "% готово" not in body
    show = _SHOW_CLOSED.findall(body)
    assert show, "ссылка «Показать N закрытых» должна быть"
    assert all(n == "1" and "closed=1" in href for href, n in show)
    assert _HIDE_CLOSED.search(body) is None
    # Старый `?hide_closed=1` — то же умолчание.
    legacy = client.get(f"/p/{entry.name}/tasks?hide_closed=1").text
    assert 'id="card-AUTH-003"' not in legacy
    assert 'id="card-AUTH-001"' in legacy


def test_board_closed_param_shows_closed_group(tasks_client) -> None:
    client, entry = tasks_client
    body = client.get(f"/p/{entry.name}/tasks?closed=1").text
    assert 'data-status-group="done"' in body
    assert 'id="card-AUTH-003"' in body
    assert "Показано 3 из 3" in body
    hide = _HIDE_CLOSED.search(body)
    assert hide is not None
    assert "closed=1" not in hide.group(1)
    assert _SHOW_CLOSED.search(body) is None


def test_closed_survives_other_controls(tasks_client) -> None:
    """Вид, план, статус-фильтры и сортировка не теряют `closed=1`."""
    client, entry = tasks_client
    url = f"/p/{entry.name}/tasks?plan=auth-bootstrap&sort=title&status=blocked&closed=1"
    body = client.get(url).text
    chains_href = re.search(r'href="([^"]*view=chains[^"]*)"', body)
    assert chains_href is not None
    assert "closed=1" in chains_href.group(1)
    sort_href = re.search(r'href="([^"]*sort=updated[^"]*)"', body)
    assert sort_href is not None
    assert "closed=1" in sort_href.group(1)
    status_href = re.search(r'href="(\?status=in_progress[^"]*)"', body)
    assert status_href is not None
    assert "closed=1" in status_href.group(1)
    plan_href = re.search(r'href="([^"]*plan=auth-bootstrap[^"]*)"', body)
    assert plan_href is not None
    assert "closed=1" in plan_href.group(1)
    all_chip = re.search(r'href="([^"]*)"[^>]*>All', body)
    assert all_chip is not None
    assert "closed=1" in all_chip.group(1)


def test_more_button_and_rows_carry_closed(tasks_client) -> None:
    client, entry = tasks_client
    _seed_todo(entry, extra=BOARD_VISIBLE_ROWS + BOARD_PAGE_ROWS)
    page = client.get(f"/p/{entry.name}/tasks?closed=1").text
    assert "closed=1" in _group_block(page, "todo")
    default = client.get(f"/p/{entry.name}/tasks").text
    assert "closed=1" not in _group_block(default, "todo")
    rows = client.get(f"/p/{entry.name}/tasks/rows?group=todo&offset=0&closed=1").text
    assert "&amp;closed=1" in rows


def test_chains_hide_closed_by_default_drops_cards_and_dangling_refs(tasks_client) -> None:
    client, entry = tasks_client
    factory = make_session_factory(make_engine(f"sqlite:///{entry.path}/.cod-doc/state.db"))
    with transactional(factory) as session:
        tasks.add_dependency(
            session,
            task_id="AUTH-001",
            blocker_task_id="AUTH-003",
            note="needs token rotation",
            author="human:test",
            project_id=sole_project_id(session),
        )
    full = client.get(f"/p/{entry.name}/tasks?view=chains&closed=1").text
    assert 'id="card-AUTH-003"' in full
    assert "#card-AUTH-003" in full
    assert _HIDE_CLOSED.search(full) is not None

    for url in ("?view=chains", "?view=chains&hide_closed=1"):
        hidden = client.get(f"/p/{entry.name}/tasks{url}").text
        assert 'id="card-AUTH-003"' not in hidden
        assert "#card-AUTH-003" not in hidden
        assert 'id="card-AUTH-001"' in hidden
        # Шапка цепочки считает закрытые, пустых колонок нет.
        assert "<strong>1</strong> done" in hidden
        lanes = hidden.count('class="chain-lane"')
        assert f"repeat({lanes}," in hidden
        show = _SHOW_CLOSED.search(hidden)
        assert show is not None
        assert "view=chains" in show.group(1)
        assert "closed=1" in show.group(1)


def test_everything_closed_offers_to_show(tasks_client) -> None:
    client, entry = tasks_client
    factory = make_session_factory(make_engine(f"sqlite:///{entry.path}/.cod-doc/state.db"))
    with transactional(factory) as session:
        for task_id in ("AUTH-001", "AUTH-002"):
            tasks.complete(
                session,
                task_id=task_id,
                author="human:test",
                project_id=sole_project_id(session),
            )
    for view in ("board", "chains"):
        body = client.get(f"/p/{entry.name}/tasks?view={view}").text
        assert "Открытых задач нет, закрыто: 3." in body
        assert 'id="card-' not in body
        show = re.search(r'<a href="([^"]*)">Показать</a>', body)
        assert show is not None
        assert "closed=1" in show.group(1)


_PLAN_ROW = re.compile(r'aria-label="Filter tasks by plan">(.*?)</nav>', re.DOTALL)
_PLAN_ARCHIVE = re.compile(r'<details class="tasks-plan-archive">(.*?)</details>', re.DOTALL)


def test_finished_and_empty_plans_go_to_chip_archive(tasks_client) -> None:
    client, entry = tasks_client
    db_path = f"{entry.path}/.cod-doc/state.db"
    add_plan(db_path, "old-done", closed_tasks=2)
    add_plan(db_path, "blank", closed_tasks=0)

    body = client.get(f"/p/{entry.name}/tasks").text
    row = _PLAN_ROW.search(body)
    archive = _PLAN_ARCHIVE.search(body)
    assert row is not None
    assert archive is not None
    assert "plan=auth-bootstrap" in row.group(1)
    assert "old-done" not in row.group(1)
    assert "blank" not in row.group(1)
    assert "Архив · 2" in archive.group(1)
    assert "plan=old-done" in archive.group(1)
    assert "plan=blank" in archive.group(1)

    # Старый URL на архивный план: чип активен и стоит в ряду.
    picked = client.get(f"/p/{entry.name}/tasks?plan=old-done").text
    row = _PLAN_ROW.search(picked)
    archive = _PLAN_ARCHIVE.search(picked)
    assert row is not None
    assert archive is not None
    assert re.search(r'l-filter-active" href="[^"]*plan=old-done', row.group(1))
    assert "old-done" not in archive.group(1)
    assert "Архив · 1" in archive.group(1)
    assert "Открытых задач нет, закрыто: 2." in picked
    assert "OLD-" in client.get(f"/p/{entry.name}/tasks?plan=old-done&closed=1").text


# ── TSR-029: в ряду только планы с активной работой ──────────────────────────

_PLAN_MORE = re.compile(r'<details class="tasks-plan-more">(.*?)</details>', re.DOTALL)


def test_plan_chips_split_active_idle_archived(tasks_client) -> None:
    """auth-bootstrap (есть in_progress) — в ряду; idle (только todo) — в «Ещё»; old-done — в архиве."""
    client, entry = tasks_client
    db_path = f"{entry.path}/.cod-doc/state.db"
    add_plan(db_path, "idle", closed_tasks=0, open_tasks=2)
    add_plan(db_path, "old-done", closed_tasks=1)

    body = client.get(f"/p/{entry.name}/tasks?closed=1&sort=title").text
    row = _PLAN_ROW.search(body)
    more = _PLAN_MORE.search(body)
    archive = _PLAN_ARCHIVE.search(body)
    assert row is not None
    assert more is not None
    assert archive is not None
    assert "plan=auth-bootstrap" in row.group(1)
    assert "plan=idle" not in row.group(1)
    assert "plan=old-done" not in row.group(1)
    assert "Ещё планов: 1" in more.group(1)
    assert "plan=idle" in more.group(1)
    assert "plan=old-done" not in more.group(1)
    assert "plan=old-done" in archive.group(1)
    assert "plan=idle" not in archive.group(1)
    # Чипы «Ещё» несут состояние страницы, как и остальные.
    idle_href = re.search(r'href="([^"]*plan=idle[^"]*)"', more.group(1))
    assert idle_href is not None
    assert "closed=1" in idle_href.group(1)
    assert "sort=title" in idle_href.group(1)

    # Выбранный план из «Ещё» — активный чип в ряду, в «Ещё» не дублируется.
    picked = client.get(f"/p/{entry.name}/tasks?plan=idle").text
    row = _PLAN_ROW.search(picked)
    assert row is not None
    assert re.search(r'l-filter-active" href="[^"]*plan=idle', row.group(1))
    assert _PLAN_MORE.search(picked) is None


def test_no_active_plans_keeps_open_plans_in_row(tasks_client) -> None:
    client, entry = tasks_client
    factory = make_session_factory(make_engine(f"sqlite:///{entry.path}/.cod-doc/state.db"))
    with transactional(factory) as session:
        tasks.complete(
            session, task_id="AUTH-002", author="human:test", project_id=sole_project_id(session)
        )
    add_plan(f"{entry.path}/.cod-doc/state.db", "idle", closed_tasks=0, open_tasks=1)

    body = client.get(f"/p/{entry.name}/tasks").text
    row = _PLAN_ROW.search(body)
    assert row is not None
    assert "plan=auth-bootstrap" in row.group(1)
    assert "plan=idle" in row.group(1)
    assert _PLAN_MORE.search(body) is None


# ── TSR-028: довески к TSR-019 ───────────────────────────────────────────────


def test_rows_endpoint_closed_group_keeps_closed_in_more_button(tasks_client) -> None:
    client, entry = tasks_client
    add_plan(f"{entry.path}/.cod-doc/state.db", "old-done", closed_tasks=BOARD_PAGE_ROWS)
    rows = client.get(f"/p/{entry.name}/tasks/rows?group=done&offset=0").text
    assert "l-more-btn" in rows
    assert "&amp;closed=1" in rows


def test_closed_toggle_keeps_status(tasks_client) -> None:
    client, entry = tasks_client
    body = client.get(f"/p/{entry.name}/tasks?status=blocked").text
    show = _SHOW_CLOSED.findall(body)
    assert show
    assert all("status=blocked" in href and "closed=1" in href for href, _n in show)
    hide = _HIDE_CLOSED.search(client.get(f"/p/{entry.name}/tasks?status=blocked&closed=1").text)
    assert hide is not None
    assert "status=blocked" in hide.group(1)
    # Невалидный status в ссылку не едет.
    bad = _SHOW_CLOSED.findall(client.get(f"/p/{entry.name}/tasks?status=bogus").text)
    assert bad
    assert all("status=" not in href for href, _n in bad)
    # Закрытый бакет в status сам включает закрытые: «Скрыть» его не несёт, иначе не сработает.
    done_hide = _HIDE_CLOSED.search(client.get(f"/p/{entry.name}/tasks?status=done").text)
    assert done_hide is not None
    assert "status=" not in done_hide.group(1)
