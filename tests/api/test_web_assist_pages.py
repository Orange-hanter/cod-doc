"""ASI-050: полные страницы ассистента — сессия, список, первая реплика без JS (RFC 37 §16.5)."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from cod_doc.api.server import app
from cod_doc.api.web.navigation import hit_url
from cod_doc.config import Config
from cod_doc.services import assist_service
from cod_doc.services.assist_service import TargetRef
from tests._ask_cli import ANSWER, READ, READY
from tests._assist_mcp import LOCAL, assist_demo, open_session, with_db  # noqa: F401
from tests._scripted_adapter import ScriptedAdapter, json_action, scripted_registered
from tests.api.test_web_assist import _gate, _wait_idle

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cod_doc.domain.ids import ProjectId

REFRESH = '<meta http-equiv="refresh" content="3">'


@pytest.fixture
def client(assist_demo: None) -> Iterator[TestClient]:  # noqa: F811
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _close(sid: str, summary: str) -> None:
    with_db(
        lambda s, pid: assist_service.close(
            s, pid, sid, caller=LOCAL, cfg=Config.load(), summary=summary
        )
    )


def test_nojs_turn_roundtrip(client: TestClient) -> None:
    r = client.get("/p/demo/assist/new", params={"kind": "question", "ref": "Q-001"})
    assert r.status_code == 200, r.text
    assert 'action="/p/demo/assist/turn"' in r.text
    assert 'name="ref" value="Q-001"' in r.text

    release = threading.Event()
    adapter = ScriptedAdapter([_gate(release, READ), json_action(READY), json_action(ANSWER)])
    with scripted_registered(adapter):
        data = {"kind": "question", "ref": "Q-001", "mode": "discuss", "text": "что решено?"}
        r = client.post("/p/demo/assist/turn", data=data)
        assert r.status_code == 303, r.text
        assert r.headers["location"] == "/p/demo/assist/AS-001"
        r = client.get("/p/demo/assist/AS-001")
        assert r.status_code == 200, r.text
        assert REFRESH in r.text
        assert "что решено?" in r.text
        release.set()
        _wait_idle()
    r = client.get("/p/demo/assist/AS-001")
    assert r.status_code == 200, r.text
    assert "Решено" in r.text
    assert "refresh" not in r.text
    # открытая сессия у предмета есть — страница первой реплики ведёт на неё
    r = client.get("/p/demo/assist/new", params={"kind": "question", "ref": "Q-001"})
    assert r.status_code == 303
    assert r.headers["location"] == "/p/demo/assist/AS-001"


def test_session_page_shows_closed_session_readonly(client: TestClient) -> None:
    sid = open_session()
    _close(sid, "ротация ключей решена через KMS")
    r = client.get(f"/p/demo/assist/{sid}")
    assert r.status_code == 200, r.text
    assert "ротация ключей решена через KMS" in r.text
    assert "l-composer" not in r.text
    assert "refresh" not in r.text


def test_sessions_list_filters(client: TestClient) -> None:
    first = open_session("question:Q-001")
    _close(first, "итог первой")
    second = open_session("question:Q-001")
    other = open_session("question:Q-002")
    r = client.get(
        "/p/demo/assist", params={"kind": "question", "ref": "Q-001", "status": "closed"}
    )
    assert r.status_code == 200, r.text
    assert f"/p/demo/assist/{first}" in r.text
    assert f"/p/demo/assist/{second}" not in r.text
    assert f"/p/demo/assist/{other}" not in r.text

    r = client.get("/p/demo/assist")
    assert r.status_code == 200, r.text
    assert all(f"/p/demo/assist/{sid}" in r.text for sid in (first, second, other))


def test_sessions_list_shows_last_50(client: TestClient) -> None:
    def make(s: Any, pid: ProjectId) -> None:
        for _ in range(51):
            sid = assist_service.open(
                s, pid, target=TargetRef("question", "Q-001"), caller=LOCAL, cfg=Config.load()
            ).session_id
            assist_service.close(s, pid, sid, caller=LOCAL, cfg=Config.load(), summary="x")

    with_db(make)
    r = client.get("/p/demo/assist")
    assert r.status_code == 200, r.text
    assert r.text.count('class="l-row-link" href="/p/demo/assist/AS-') == 50
    assert "/p/demo/assist/AS-051" in r.text
    assert '/p/demo/assist/AS-001"' not in r.text


def test_unknown_session_is_404(client: TestClient) -> None:
    assert client.get("/p/demo/assist/AS-404").status_code == 404


def test_hit_url_for_assist() -> None:
    assert hit_url("demo", "assist", "AS-001") == "/p/demo/assist/AS-001"
