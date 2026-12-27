"""ASI-051: чипы контекста, поиск «приложить» и закрытие сессии в вебе (RFC 37 §16.1)."""

from __future__ import annotations

import json
import sqlite3
import threading
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from cod_doc.api.server import app
from cod_doc.config import Config
from cod_doc.domain.entities import DocumentStatus, DocumentType
from cod_doc.infra.models import AssistSessionModel
from cod_doc.services import adr_service, doc_service, search_service
from cod_doc.services.llm_privacy import IGNORE_FILE
from tests._ask_cli import ANSWER, READ, READY
from tests._assist_mcp import assist_demo, open_session, with_db  # noqa: F401
from tests._scripted_adapter import ScriptedAdapter, json_action, scripted_registered, text
from tests.api.test_web_assist import _gate, _login_as, _wait_idle, oidc  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cod_doc.domain.ids import ProjectId

HX = {"HX-Request": "true"}


@pytest.fixture
def client(assist_demo: None) -> Iterator[TestClient]:  # noqa: F811
    def corpus(s: Any, pid: ProjectId) -> None:
        adr_service.create(s, project_id=pid, title="KMS", adr_id="ADR-001", author="human:a")
        for key in ("guide", "secret"):
            doc_service.create(
                s, project_id=pid, doc_key=key, type=DocumentType.GUIDE,
                status=DocumentStatus.DRAFT, title=f"{key} guide", author="human:a",
            )  # fmt: skip
        search_service.reindex_all(s, pid)

    with_db(corpus)
    entry = Config.load().get_project("demo")
    assert entry is not None
    ignore = Path(entry.path) / IGNORE_FILE
    ignore.parent.mkdir(exist_ok=True)
    ignore.write_text("doc:secret\n", encoding="utf-8")
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _chips(sid: str) -> list[dict[str, Any]]:
    return list(
        with_db(
            lambda s, _pid: s.scalars(
                select(AssistSessionModel.context_json).where(AssistSessionModel.session_id == sid)
            ).one()
        )
    )


def test_context_add_and_remove(client: TestClient) -> None:
    sid = open_session()
    r = client.post(f"/p/demo/assist/{sid}/context", data={"add": "adr:ADR-001"}, headers=HX)
    assert r.status_code == 200, r.text
    assert 'id="assist-chips"' in r.text
    assert 'aria-label="Убрать adr:ADR-001"' in r.text
    assert r.text.count("l-chip-remove") == 1  # у чипа предмета кнопки снятия нет

    r = client.post(f"/p/demo/assist/{sid}/context", data={"remove": "adr:ADR-001"}, headers=HX)
    assert r.status_code == 200, r.text
    assert "adr:ADR-001" not in r.text
    assert "l-chip-remove" not in r.text
    assert [c["ref"] for c in _chips(sid)] == ["question:Q-001"]


def test_context_change_blocked_during_active_turn(client: TestClient) -> None:
    release = threading.Event()
    adapter = ScriptedAdapter([_gate(release, READ), json_action(READY), json_action(ANSWER)])
    with scripted_registered(adapter):
        data = {"kind": "question", "ref": "Q-001", "mode": "discuss", "text": "?"}
        assert client.post("/p/demo/assist/turn", data=data, headers=HX).status_code == 200
        before = _chips("AS-001")
        r = client.post("/p/demo/assist/AS-001/context", data={"add": "adr:ADR-001"}, headers=HX)
        assert r.status_code == 200, r.text
        assert r.headers["X-Assist-State"] == "busy"
        assert 'id="assist-chips"' in r.text
        assert _chips("AS-001") == before
        release.set()
        _wait_idle()


def test_attach_search_returns_refs(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    r = client.get("/p/demo/assist/attach", params={"q": "guide", "sid": "AS-001"})
    assert r.status_code == 200, r.text
    assert 'data-ref="document:guide"' in r.text

    def boom(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("пустой запрос не ходит в FTS")

    with monkeypatch.context() as m:
        m.setattr(search_service, "search", boom)
        r = client.get("/p/demo/assist/attach", params={"q": "  "})
    assert r.status_code == 200, r.text
    assert "data-ref" not in r.text
    assert "l-assist-attach-hint" in r.text

    entry = Config.load().get_project("demo")
    assert entry is not None
    with sqlite3.connect(Path(entry.path) / ".cod-doc" / "state.db") as conn:
        conn.execute("DROP TABLE db_search_idx")
    r = client.get("/p/demo/assist/attach", params={"q": "guide"})
    assert r.status_code == 200, r.text
    assert "l-assist-attach-hint" in r.text


def test_attach_respects_llm_ignore(client: TestClient) -> None:
    r = client.get("/p/demo/assist/attach", params={"q": "guide"})
    assert r.status_code == 200, r.text
    assert 'data-ref="document:guide"' in r.text
    assert "document:secret" not in r.text


def test_close_returns_fresh_panel(client: TestClient) -> None:
    sid = open_session()
    with scripted_registered(ScriptedAdapter([text("Итог: решили через KMS")])):
        r = client.post(f"/p/demo/assist/{sid}/close", headers=HX)
    assert r.status_code == 200, r.text
    assert 'id="assist-panel"' in r.text
    assert 'name="sid" value=""' in r.text  # композер без сессии: следующий ход откроет новую
    assert f"/assist/{sid}/close" not in r.text
    status, summary = with_db(
        lambda s, _pid: s.execute(
            select(AssistSessionModel.status, AssistSessionModel.summary)
        ).one()
    )
    assert status == "closed"
    assert summary


@pytest.mark.usefixtures("oidc")
@pytest.mark.parametrize("role", ["reader", "responder"])
def test_context_and_close_require_writer(client: TestClient, role: str) -> None:
    sid = open_session()
    _login_as(client, role)
    r = client.post(f"/p/demo/assist/{sid}/context", data={"add": "adr:ADR-001"}, headers=HX)
    assert r.status_code == 403, r.text
    assert client.post(f"/p/demo/assist/{sid}/close", headers=HX).status_code == 403
    assert [c["ref"] for c in _chips(sid)] == ["question:Q-001"]


class _Attrs(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(dict(attrs))


def test_chip_remove_vals_are_escaped(client: TestClient) -> None:
    """hx-vals чипа — JSON в атрибуте: кавычки ref не закрывают атрибут и не вводят новый."""
    hostile = 'adr:X" onmouseover="x'
    sid = open_session()

    def plant(s: Any, _pid: int) -> None:
        row = s.scalars(
            select(AssistSessionModel).where(AssistSessionModel.session_id == sid)
        ).one()
        chip = {"ref": hostile, "source": "attached", "by": "human:a", "excluded": False}
        row.context_json = [*row.context_json, chip]

    with_db(plant)
    parser = _Attrs()
    parser.feed(client.get(f"/p/demo/assist/{sid}").text)
    assert not any("onmouseover" in a for a in parser.tags)
    vals = [a.get("hx-vals") or "" for a in parser.tags if a.get("class") == "l-chip-remove"]
    assert [json.loads(v) for v in vals] == [{"remove": hostile}]

    parser = _Attrs()
    parser.feed(client.get("/p/demo/assist/attach", params={"q": "guide", "sid": sid}).text)
    items = [a for a in parser.tags if a.get("class") == "l-assist-attach-item"]
    assert items
    assert all(json.loads(a.get("hx-vals") or "") == {"add": a["data-ref"]} for a in items)
