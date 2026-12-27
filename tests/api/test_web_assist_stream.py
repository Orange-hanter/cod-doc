"""ASI-083: SSE-маршрут хода — блоки ответа из концентратора, доступ, разрыв, экранирование."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from cod_doc.agent.adapters.base import AdapterCapabilities
from cod_doc.api import deps
from cod_doc.api.server import app
from cod_doc.api.web.pages import assist as page
from cod_doc.config import Config
from cod_doc.infra.models import AssistTurnModel
from cod_doc.services.assist_service import streaming
from cod_doc.services.assist_service.protocol import StreamEvent
from tests._ask_cli import READY
from tests._assist_mcp import assist_demo, with_db  # noqa: F401
from tests._scripted_adapter import ScriptedAdapter, json_action, scripted_registered
from tests.api.test_web_assist import (  # noqa: F401
    _gate,
    _login_as,
    _post_turn,
    _queued_turn,
    _wait_idle,
    oidc,
)
from tests.api.test_web_assist_off import _off

if TYPE_CHECKING:
    from collections.abc import Iterator, MutableMapping

HX = {"HX-Request": "true"}
SSE = {"Accept": "text/event-stream"}
STREAMING = AdapterCapabilities(json_mode=True, streaming=True)
URL = "/p/demo/assist/AS-001/turns/1/stream"
BLOCKS = [
    {"text": "Первый [E1].", "cites": ["E1"]},
    {"text": "Второй без цитаты.", "cites": []},
    {"text": "Третий <script>alert(1)</script> конец.", "cites": ["E1"]},
]
ANSWER = {"action": "answer", "blocks": BLOCKS}


@pytest.fixture
def client(assist_demo: None) -> Iterator[TestClient]:  # noqa: F811
    with TestClient(app, follow_redirects=False) as c:
        deps.get_config().assist.stream = True  # конфиг грузит старт приложения
        yield c


def _frames(body: str) -> list[tuple[str, dict[str, Any]]]:
    out = []
    for raw in body.split("\n\n"):
        lines = dict(line.split(": ", 1) for line in raw.splitlines() if not line.startswith(":"))
        if lines:
            out.append((lines["event"], json.loads(lines["data"])))
    return out


def _subscribers() -> int:
    return sum(len(h.queues) for h in streaming._HUBS.values())


def _release_when_subscribed(release: threading.Event) -> threading.Thread:
    def wait() -> None:
        for _ in range(500):
            if _subscribers():
                break
            time.sleep(0.01)
        release.set()

    thread = threading.Thread(target=wait)
    thread.start()
    return thread


def _streamed_turn(client: TestClient) -> tuple[Any, Any]:
    """Ход, чей ответ ждёт подписчика; вернуть ответ POST хода и ответ SSE."""
    release = threading.Event()
    adapter = ScriptedAdapter(
        [json_action(READY), _gate(release, ANSWER)], capabilities=STREAMING, chunk_chars=9
    )
    with scripted_registered(adapter):
        turn = _post_turn(client)
        waiter = _release_when_subscribed(release)
        sse = client.get(URL, headers=SSE)
        waiter.join()
        _wait_idle()
    return turn, sse


def test_sse_emits_blocks_then_done(client: TestClient) -> None:
    turn, sse = _streamed_turn(client)
    assert f'data-stream-url="{URL}"' in turn.text
    assert sse.status_code == 200, sse.text
    assert sse.headers["content-type"].startswith("text/event-stream")
    assert sse.headers["cache-control"] == "no-cache"
    assert sse.headers["x-accel-buffering"] == "no"
    frames = _frames(sse.text)
    assert [kind for kind, _ in frames] == ["block", "block", "block", "done"]
    assert [d["index"] for _, d in frames[:3]] == [0, 1, 2]
    first, second = frames[0][1]["html"], frames[1][1]["html"]
    assert "Первый" in first and "E1" in first and "не подтверждено" not in first
    assert "не подтверждено" in second  # та же проверка цитат, что у итоговой реплики
    assert _subscribers() == 0


def test_block_html_is_escaped(client: TestClient) -> None:
    _, sse = _streamed_turn(client)
    third = _frames(sse.text)[2][1]["html"]
    assert "Третий" in third
    assert "<script" not in third


def test_sse_for_finished_turn_returns_done_immediately(client: TestClient) -> None:
    _streamed_turn(client)
    sse = client.get(URL, headers=SSE)
    assert sse.status_code == 200
    assert _frames(sse.text) == [("done", {})]


def test_sse_disabled_returns_204(client: TestClient) -> None:
    deps.get_config().assist.stream = False
    release = threading.Event()
    with scripted_registered(ScriptedAdapter([json_action(READY), _gate(release, ANSWER)])):
        turn = _post_turn(client)
        assert 'id="assist-live"' in turn.text
        assert "hx-get=" in turn.text  # ход идёт
        assert "data-stream-url" not in turn.text
        assert client.get(URL, headers=SSE).status_code == 204
        release.set()
        _wait_idle()


@pytest.mark.usefixtures("oidc")
def test_sse_respects_access(client: TestClient) -> None:
    _queued_turn("human:alice")
    _login_as(client, "reader")
    assert client.get("/p/other/assist/AS-001/turns/1/stream", headers=SSE).status_code == 403
    assert client.get("/p/demo/assist/AS-404/turns/1/stream", headers=SSE).status_code == 404
    _off()
    assert client.get(URL, headers=SSE).status_code == 404


async def _call(scope: dict[str, Any], disconnect: asyncio.Event, sent: list[Any]) -> None:
    """Приложение по ASGI, как его зовёт uvicorn (spec 2.4): разрыв — только в receive."""
    requested = False

    async def receive() -> dict[str, Any]:
        nonlocal requested
        if not requested:
            requested = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    await app(scope, receive, send)


async def test_sse_client_disconnect_releases_subscription(
    assist_demo: None,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = Config.load()
    cfg.assist.stream = True
    deps.set_config(cfg)  # без старта приложения: его lifespan здесь не идёт
    monkeypatch.setattr(page, "SSE_PING_S", 0.05)
    _queued_turn("human:web")
    turn_id, pid = with_db(lambda s, p: (s.scalars(select(AssistTurnModel)).one().row_id, p))
    key = (pid, turn_id)
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": URL, "raw_path": URL.encode(),
        "query_string": b"", "root_path": "", "headers": [(b"accept", b"text/event-stream")],
        "client": ("127.0.0.1", 1), "server": ("testserver", 80),
    }  # fmt: skip

    async def until(condition: Any) -> None:
        for _ in range(300):
            if condition():
                return
            await asyncio.sleep(0.01)
        pytest.fail("не дождались условия")

    for end in ("disconnect", "turn_done"):
        streaming.open(key)
        disconnect = asyncio.Event()
        sent: list[Any] = []
        handler = asyncio.create_task(_call(scope, disconnect, sent))
        await until(lambda: streaming.subscribers(key) == 1)
        streaming.publish(key, StreamEvent("block", 0, "x"))
        if end == "disconnect":
            disconnect.set()  # клиент ушёл, ход продолжается: генератор обязан уйти сам
        else:
            streaming.close(key)  # ход завершён (и остановка сервера: shutdown отменяет ход)
        await asyncio.wait_for(handler, 5)
        assert streaming.subscribers(key) == 0, end
        streaming.close(key)
        body = b"".join(m.get("body", b"") for m in sent).decode()
        assert "event: block" in body, end


def test_script_streams_without_reconnect() -> None:
    """Клиент: нативный EventSource без авто-переподключения, блок — через htmx.swap."""
    js = (Path(page.__file__).parents[3] / "static" / "cod_doc_assist.js").read_text("utf-8")
    assert "new EventSource(url)" in js
    assert "es.onerror = closeStream" in js
    assert "window.codDocAssistStream = es" in js
    assert "streamed.has(url)" in js  # done → refresh → тот же адрес не переоткрывается
    assert "window.htmx.swap(body" in js
