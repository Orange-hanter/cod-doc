"""ASI-052 (RFC 37 §16.3, §22.3): текущий объект страницы, док панели и вход «Ассистент»."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from cod_doc.api.server import app
from cod_doc.api.web import assist_ui as aui
from cod_doc.config import Config
from cod_doc.domain.entities import AssistAccessLevel, DocumentStatus, DocumentType
from cod_doc.services import doc_service
from cod_doc.services.assist_service import policy
from tests._assist_mcp import LOCAL, assist_demo, with_db  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Iterator

SCRIPT = '<script defer src="/static/cod_doc_assist.js'


@pytest.fixture
def client(assist_demo: None) -> Iterator[TestClient]:  # noqa: F811
    def corpus(s: Any, pid: int) -> None:
        doc = doc_service.create(
            s, project_id=pid, doc_key="guide", type=DocumentType.GUIDE,
            status=DocumentStatus.DRAFT, title="Guide", author="human:a",
        )  # fmt: skip
        assert doc.row_id is not None
        doc_service.add_section(
            s, project_id=pid, document_id=doc.row_id, anchor="intro", heading="Intro",
            level=2, position=0, body="текст", author="human:a",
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
    assert SCRIPT in r.text


def test_document_page_declares_target(client: TestClient) -> None:
    r = client.get("/p/demo/docs/guide")
    assert r.status_code == 200, r.text
    assert 'data-assist-kind="document" data-assist-ref="guide"' in r.text
    assert 'data-anchor="intro"' in r.text
    # шторка — фрагмент без base.html: ни дока, ни атрибутов
    peek = client.get("/p/demo/docs/guide", params={"peek": 1})
    assert peek.status_code == 200, peek.text
    assert "data-assist-kind" not in peek.text
    assert "assist-dock" not in peek.text


def test_page_without_target_has_no_kind(client: TestClient) -> None:
    r = client.get("/p/demo/tasks")
    assert r.status_code == 200, r.text
    assert 'id="assist-dock"' in r.text
    assert "data-assist-kind" not in r.text
    assert 'data-assist-screen="tasks_list"' in r.text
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
