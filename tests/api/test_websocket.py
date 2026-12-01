"""COD-062 / COD-065: WebSocket endpoint pushes event_bus messages to browsers."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from tests._assist_mcp import assist_demo  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def ws_client(tmp_path: Path):
    repo = tmp_path / "ws-demo"
    repo.mkdir()
    entry = ProjectEntry(name="demo", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/m", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)
    Project(entry).init()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield client, entry


def test_ws_rejects_unknown_project(ws_client) -> None:
    client, _ = ws_client
    from starlette.websockets import WebSocketDisconnect

    with (
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/ws/projects/nope") as ws,
    ):
        ws.receive_json()


def test_ws_sends_hello_then_streams_events(ws_client) -> None:
    client, entry = ws_client
    from cod_doc.services import event_bus

    with client.websocket_connect(f"/ws/projects/{entry.name}") as ws:
        hello = ws.receive_json()
        assert hello["kind"] == "hello"
        assert hello["project"] == entry.name

        async def fire() -> None:
            await event_bus.publish(
                entry.name,
                "task.status_changed",
                {"task_id": "DEMO-001", "old": "pending", "new": "in-progress"},
            )

        # The TestClient runs the websocket handler on its own portal/loop;
        # publish via the same portal so subscribers actually fire.
        from anyio.from_thread import start_blocking_portal

        with start_blocking_portal() as portal:
            portal.call(fire)

        msg = ws.receive_json()
        assert msg["kind"] == "task.status_changed"
        assert msg["payload"]["task_id"] == "DEMO-001"


def test_ws_does_not_receive_other_projects_events(ws_client, tmp_path: Path) -> None:
    client, entry = ws_client
    # Register a second project so its events stay isolated.
    other_root = tmp_path / "other-proj"
    other_root.mkdir()
    other = ProjectEntry(name="other", path=str(other_root))
    import cod_doc.api.deps as deps

    deps.get_config().add_project(other)
    Project(other).init()

    from cod_doc.services import event_bus

    with client.websocket_connect(f"/ws/projects/{entry.name}") as ws:
        ws.receive_json()  # hello

        from anyio.from_thread import start_blocking_portal

        with start_blocking_portal() as portal:
            portal.call(event_bus.publish, "other", "task.status_changed", {"x": 1})
            portal.call(event_bus.publish, entry.name, "task.created", {"y": 2})

        msg = ws.receive_json()
        assert msg["kind"] == "task.created"
        assert msg["payload"] == {"y": 2}


def test_project_page_carries_data_project_attr(ws_client) -> None:
    """Pages under /p/{slug}/* expose data-project so the JS opens a WS."""
    client, entry = ws_client
    r = client.get(f"/p/{entry.name}")
    assert r.status_code == 200
    body = r.text
    assert f'data-project="{entry.name}"' in body
    assert 'id="cod-ws-dot"' in body
    assert "cod_doc_ws.js" in body


def test_non_project_page_omits_data_project(ws_client) -> None:
    client, _ = ws_client
    r = client.get("/")
    assert r.status_code == 200
    assert "data-project=" not in r.text
    assert 'id="cod-ws-dot"' not in r.text


def test_ws_stream_crash_closes_gracefully(ws_client, monkeypatch) -> None:
    """STB-010: a non-disconnect crash in the stream loop is caught — the
    server logs and closes with 1011 instead of bubbling an unhandled error."""
    from starlette.websockets import WebSocketDisconnect

    from cod_doc.services import event_bus

    def boom(_slug):
        raise RuntimeError("subscribe boom")

    monkeypatch.setattr(event_bus, "subscribe", boom)

    client, entry = ws_client
    with client.websocket_connect(f"/ws/projects/{entry.name}") as ws:
        assert ws.receive_json()["kind"] == "hello"
        # subscribe() raises → handler hits the defensive `except Exception`
        # and closes the socket; the next receive observes the disconnect.
        with pytest.raises(WebSocketDisconnect):
            ws.receive_json()


def test_assist_events_reach_project_feed(assist_demo: None) -> None:  # noqa: F811
    """ASI-054: ход в процессе приложения публикует assist.* в ленту проекта — без текста."""
    import json
    import time

    from cod_doc.api.server import app
    from cod_doc.services import event_bus
    from tests._ask_cli import ANSWER, READ, READY
    from tests._scripted_adapter import ScriptedAdapter, json_action, scripted_registered
    from tests.api.test_web_assist import _wait_idle

    adapter = ScriptedAdapter([json_action(READ), json_action(READY), json_action(ANSWER)])
    with (
        TestClient(app, follow_redirects=False) as client,
        scripted_registered(adapter),
        client.websocket_connect("/ws/projects/demo") as ws,
    ):
        assert ws.receive_json()["kind"] == "hello"
        for _ in range(200):  # hello уходит до подписки на шину
            if event_bus.active_subscribers("demo"):
                break
            time.sleep(0.01)
        data = {"kind": "question", "ref": "Q-001", "mode": "discuss", "text": "что решено?"}
        r = client.post("/p/demo/assist/turn", data=data, headers={"HX-Request": "true"})
        assert r.status_code == 200, r.text
        _wait_idle()
        frames: list[str] = []
        while not frames or '"assist.turn_done"' not in frames[-1]:
            frames.append(ws.receive_text())

    msgs = [json.loads(f) for f in frames if '"assist.' in f]
    kinds = [m["kind"] for m in msgs]
    assert kinds[0] == "assist.turn_started" and kinds[-1] == "assist.turn_done"
    assert "assist.step" in kinds
    for m in msgs:
        assert m["payload"]["session_id"] == "AS-001" and m["payload"]["turn_no"] == 1
        if m["kind"] != "assist.turn_started":
            assert isinstance(m["payload"]["seq"], int)
    raw = "".join(frames)
    assert "Решено" not in raw and "что решено?" not in raw  # реплик в событиях нет
