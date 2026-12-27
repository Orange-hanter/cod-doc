"""ASI-052 (RFC 37 §16.3, §22.3): текущий объект страницы, док панели и вход «Ассистент»."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from cod_doc.api.server import app
from cod_doc.api.web import assist_ui as aui
from cod_doc.config import Config
from cod_doc.domain.entities import (
    AssistAccessLevel,
    DocumentStatus,
    DocumentType,
    Priority,
    TaskType,
)
from cod_doc.services import adr_service, doc_service, plan_service, story_service, task_service
from cod_doc.services.assist_service import policy
from tests._assist_mcp import LOCAL, assist_demo, open_session, say, with_db  # noqa: F401
from tests._json import as_json
from tests._roles import role

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cod_doc.domain.ids import ProjectId

SCRIPT = '<script defer src="/static/cod_doc_assist.js'


@pytest.fixture
def client(assist_demo: None) -> Iterator[TestClient]:  # noqa: F811
    def corpus(s: Any, pid: ProjectId) -> None:
        doc = doc_service.create(
            s, project_id=pid, doc_key="guide", type=DocumentType.GUIDE,
            status=DocumentStatus.DRAFT, title="Guide", author="human:a",
        )  # fmt: skip
        assert doc.row_id is not None
        doc_service.add_section(
            s, project_id=pid, document_id=doc.row_id, anchor="intro", heading="Intro",
            level=2, position=0, body="текст", author="human:a",
        )  # fmt: skip
        plan = plan_service.create_plan(
            s, project_id=pid, scope="pl", principle=None, author="human:a"
        )
        sec = plan_service.create_section(
            s, project_id=pid, plan_scope="pl", letter="A", title="Ядро", author="human:a"
        )
        assert plan.row_id is not None and sec.row_id is not None
        task_service.create(
            s, project_id=pid, plan_id=plan.row_id, section_id=sec.row_id, task_id="TSK-001",
            title="Задача", type=TaskType.FEATURE, priority=Priority.MEDIUM, author="human:a",
        )  # fmt: skip

    with_db(corpus)
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _set_level(level: AssistAccessLevel) -> None:
    with_db(
        lambda s, pid: policy.policy_set(
            s, pid, caller=LOCAL, access_level=level, cfg=Config.load()
        )
    )


def test_question_page_declares_target(client: TestClient) -> None:
    r = client.get("/p/demo/questions/Q-001")
    assert r.status_code == 200, r.text
    assert '<main class="content" data-assist-kind="question" data-assist-ref="Q-001"' in r.text
    assert 'id="assist-dock"' in r.text
    assert 'href="/p/demo/assist/new?kind=question&amp;ref=Q-001"' in r.text
    assert 'id="assist-open"' in r.text
    # ADR-022 D4: кнопка компактная — подпись не видна, только в aria-label.
    assert 'aria-label="Ассистент"' in r.text
    assert "l-assist-open-label" not in r.text
    assert SCRIPT in r.text


def test_document_page_declares_target(client: TestClient) -> None:
    r = client.get("/p/demo/docs/guide")
    assert r.status_code == 200, r.text
    assert 'data-assist-kind="document" data-assist-ref="guide"' in r.text
    assert 'data-anchor="intro"' in r.text
    # шторка — фрагмент без base.html: дока нет, предмет — на корне карточки (ASI-067)
    peek = client.get("/p/demo/docs/guide", params={"peek": 1})
    assert peek.status_code == 200, peek.text
    assert "assist-dock" not in peek.text


def test_page_without_target_has_no_kind(client: TestClient) -> None:
    r = client.get("/p/demo/tasks")
    assert r.status_code == 200, r.text
    assert 'id="assist-dock"' in r.text
    assert '<main class="content" data-assist-screen="tasks_list">' in r.text  # строки — ASI-077
    assert 'href="/p/demo/assist/new?screen=tasks_list"' in r.text


def test_node_pages_have_no_assist(client: TestClient) -> None:
    for path in ("/", "/settings", "/ui/kit"):
        r = client.get(path)
        assert r.status_code == 200, (path, r.text)
        for marker in ("assist-dock", "assist-open", "cod_doc_assist.js"):
            assert marker not in r.text, (path, marker)


def test_off_level_hides_entry(client: TestClient) -> None:
    _set_level(AssistAccessLevel.OFF)
    aui.assist_ui_invalidate("demo")
    r = client.get("/p/demo/questions/Q-001")
    assert r.status_code == 200, r.text
    for marker in ("assist-dock", "assist-open", "cod_doc_assist.js", "data-assist-"):
        assert marker not in r.text, marker


def test_assist_ui_cache_expires(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [1000.0]
    monkeypatch.setattr(aui, "_clock", lambda: now[0])
    assert aui.assist_ui("demo") == aui.AssistUi(enabled=True, level="read", llm_ready=True)

    _set_level(AssistAccessLevel.OFF)
    now[0] += 4.9
    assert aui.assist_ui("demo").enabled  # ещё в кэше
    now[0] += 0.2
    assert aui.assist_ui("demo") == aui.AssistUi(enabled=False, level="off", llm_ready=True)

    _set_level(AssistAccessLevel.DRAFT)
    aui.assist_ui_invalidate("demo")
    assert aui.assist_ui("demo").level == "draft"


def test_assist_ui_unknown_project_is_off() -> None:
    assert aui.assist_ui("nope") == aui.AssistUi(enabled=False, level="off", llm_ready=False)


# --- ASI-067: шторка peek, страница задачи, кнопка у заголовка секции -----------------


def _peek_root(html: str, cls: str) -> str:
    m = re.search(rf'<article class="peek-doc {cls}"[^>]*>', html)
    assert m is not None, html[:500]
    return m.group(0)


def test_peek_fragments_declare_target(client: TestClient) -> None:
    task = client.get("/p/demo/tasks/TSK-001", params={"peek": 1})
    assert task.status_code == 200, task.text
    assert 'data-assist-kind="task" data-assist-ref="TSK-001"' in _peek_root(task.text, "peek-task")
    doc = client.get("/p/demo/docs/guide", params={"peek": 1})
    assert 'data-assist-kind="document" data-assist-ref="guide"' in _peek_root(
        doc.text, "peek-document"
    )

    _set_level(AssistAccessLevel.OFF)
    aui.assist_ui_invalidate("demo")
    for path in ("/p/demo/tasks/TSK-001", "/p/demo/docs/guide"):
        r = client.get(path, params={"peek": 1})
        assert r.status_code == 200, r.text
        assert "data-assist-" not in r.text, path


def _dialog(html: str) -> str:
    m = re.search(r'<dialog id="peek".*?</dialog>', html, re.DOTALL)
    assert m is not None
    return m.group(0)


def test_peek_shell_has_assist_dock(client: TestClient) -> None:
    r = client.get("/p/demo/tasks")
    assert r.status_code == 200, r.text
    assert 'id="peek-assist-dock"' in _dialog(r.text)
    assert r.text.count('id="peek-assist-dock"') == 1

    _set_level(AssistAccessLevel.OFF)
    aui.assist_ui_invalidate("demo")
    r = client.get("/p/demo/tasks")
    assert "peek-assist-dock" not in r.text
    assert '<dialog id="peek"' in r.text  # шторка сама остаётся


def test_task_page_declares_target_and_sessions(client: TestClient) -> None:
    r = client.get("/p/demo/tasks/TSK-001")
    assert r.status_code == 200, r.text
    assert '<main class="content" data-assist-kind="task" data-assist-ref="TSK-001"' in r.text
    assert "Сессии ассистента" not in r.text

    sid = open_session("task:TSK-001")
    r = client.get("/p/demo/tasks/TSK-001")
    assert "Сессии ассистента" in r.text
    assert f'href="/p/demo/assist/{sid}"' in r.text


def test_section_heading_has_assist_button(client: TestClient) -> None:
    r = client.get("/p/demo/docs/guide")
    assert r.status_code == 200, r.text
    button = re.search(r'<button[^>]*data-assist-kind="section"[^>]*>', r.text)
    assert button is not None
    assert 'data-assist-ref="guide#intro"' in button.group(0)
    assert 'type="button"' in button.group(0)

    peek = client.get("/p/demo/docs/guide", params={"peek": 1})
    assert 'data-assist-kind="section"' not in peek.text

    _set_level(AssistAccessLevel.OFF)
    aui.assist_ui_invalidate("demo")
    r = client.get("/p/demo/docs/guide")
    assert 'data-assist-kind="section"' not in r.text


def test_user_message_shows_selection(client: TestClient) -> None:
    """Выделение уходит в payload реплики (ASI-053); лента показывает его цитатой."""
    sid = open_session("section:guide#intro")
    hostile = "<img src=x onerror=alert(1)> выделено"
    say(sid, "user", "text", "объясни", {"selection": {"text": hostile, "anchor": None}},
        at=datetime.now(UTC))  # fmt: skip
    r = client.get(f"/p/demo/assist/{sid}/messages", headers={"HX-Request": "true"})
    assert r.status_code == 200, r.text
    quote = re.search(r'<blockquote class="l-assist-quote">([^<]*)</blockquote>', r.text)
    assert quote is not None, r.text
    assert quote.group(1) == "&lt;img src=x onerror=alert(1)&gt; выделено"


# --- ASI-071: страницы плана, истории и ADR -----------------------------------------------


def _story_and_adr(s: Any, pid: ProjectId) -> None:
    story_service.create(
        s, project_id=pid, story_id="US-001", acted_by=role(s, pid, "аналитик"),
        narrative="Хочу выгружать отчёт, чтобы считать в таблице", priority=Priority.MEDIUM,
        author="human:a",
    )  # fmt: skip
    adr_service.create(s, project_id=pid, title="Формат экспорта", author="human:a",
                       adr_id="ADR-001")  # fmt: skip


def _plan_row_id() -> int:
    return int(
        with_db(lambda s, pid: as_json(plan_service.get_by_scope(s, "pl", project_id=pid)).row_id)
    )


def _subject_pages() -> list[tuple[str, str, str]]:
    """(адрес страницы, kind, ref) — ref плана — scope, а не row_id из адреса."""
    with_db(_story_and_adr)
    return [
        (f"/p/demo/plans/{_plan_row_id()}", "plan", "pl"),
        ("/p/demo/stories/US-001", "story", "US-001"),
        ("/p/demo/adr/ADR-001", "adr", "ADR-001"),
    ]


def test_plan_story_adr_pages_declare_target(client: TestClient) -> None:
    for path, kind, ref in _subject_pages():
        r = client.get(path)
        assert r.status_code == 200, (path, r.text)
        main = f'<main class="content" data-assist-kind="{kind}" data-assist-ref="{ref}"'
        assert main in r.text, path


@pytest.mark.parametrize("index", [0, 1, 2], ids=["plan", "story", "adr"])
def test_subject_pages_show_sessions_block(client: TestClient, index: int) -> None:
    path, kind, ref = _subject_pages()[index]
    r = client.get(path)
    assert r.status_code == 200, r.text
    assert "Сессии ассистента" not in r.text

    sid = open_session(f"{kind}:{ref}")
    r = client.get(path)
    assert "Сессии ассистента" in r.text
    assert f'href="/p/demo/assist/{sid}"' in r.text


# --- ASI-077: строки списков несут предмет для ⌘J по фокусу клавиатуры -----------------


@pytest.mark.parametrize(
    ("path", "kind", "ref"),
    [
        ("/p/demo/tasks", "task", "TSK-001"),
        ("/p/demo/questions", "question", "Q-001"),
        ("/p/demo/docs", "document", "guide"),
        ("/p/demo/stories", "story", "US-001"),
        ("/p/demo/adr", "adr", "ADR-001"),
        ("/p/demo/plans", "plan", "pl"),
    ],
    ids=["tasks", "questions", "docs", "stories", "adr", "plans"],
)
def test_list_rows_carry_targets(client: TestClient, path: str, kind: str, ref: str) -> None:
    with_db(_story_and_adr)
    r = client.get(path)
    assert r.status_code == 200, (path, r.text)
    row = re.search(
        rf'<(?:article|tr)\b[^>]*data-assist-kind="{kind}" data-assist-ref="{re.escape(ref)}"',
        r.text,
    )
    assert row is not None, path

    _set_level(AssistAccessLevel.OFF)
    aui.assist_ui_invalidate("demo")
    r = client.get(path)
    assert r.status_code == 200, (path, r.text)
    assert "data-assist-" not in r.text, path


def test_search_page_declares_screen(client: TestClient) -> None:
    r = client.get("/p/demo/search", params={"q": "guide"})
    assert r.status_code == 200, r.text
    assert '<main class="content" data-assist-screen="search_page">' in r.text
    assert 'href="/p/demo/assist/new?screen=search_page"' in r.text
