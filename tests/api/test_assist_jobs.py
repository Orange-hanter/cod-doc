"""ASI-047: веб-процесс восстанавливает прерванные ходы и гасит фоновые на остановке.

Реестр фоновых задач хода — ``assist_service.background`` (RFC 37 §22.3), его
поведение — ``tests/services/test_assist_background.py``; второй ход в сессии
запрещает ``turn_start`` (``AssistBusyError``) и условный claim ``turn_run``.
"""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from cod_doc.api import deps
from cod_doc.api import server as api_server
from cod_doc.config import Config, ProjectEntry
from cod_doc.domain.entities import AssistMode
from cod_doc.infra.models import AssistTurnModel
from cod_doc.services.assist_service import TargetRef, background, read_tools, turn_start
from tests._ask_cli import ANSWER, READ, READY, script
from tests._assist_mcp import LOCAL, assist_demo, tool, with_db  # noqa: F401
from tests._scripted_adapter import scripted_registered

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def _turn(ref: str, *, stale: bool) -> None:
    def start(s: Session, pid: ProjectId) -> None:
        ticket = turn_start(
            s, pid, text="x", mode=AssistMode.DISCUSS, caller=LOCAL,
            target=TargetRef("question", ref), cfg=Config.load(),
        )  # fmt: skip
        if stale:
            old = datetime.now(UTC) - timedelta(hours=1)
            s.execute(
                update(AssistTurnModel)
                .where(AssistTurnModel.row_id == ticket.turn_id)
                .values(status="running", created_at=old, heartbeat_at=old)
            )

    with_db(start)


@pytest.mark.usefixtures("assist_demo")
def test_recover_marks_stale_turns_on_startup() -> None:
    _turn("Q-001", stale=True)
    _turn("Q-002", stale=False)
    with TestClient(api_server.app):
        pass
    turns = with_db(lambda s, _pid: list(s.scalars(select(AssistTurnModel))))
    # свежий ход мог исполнять другой процесс (MCP-демон, CLI): его не трогаем
    assert sorted((t.status, t.stopped) for t in turns) == [
        ("done", "interrupted"),
        ("queued", None),
    ]


def _only_turn() -> AssistTurnModel:
    turn: AssistTurnModel = with_db(lambda s, _pid: s.scalars(select(AssistTurnModel)).one())
    return turn


@pytest.mark.usefixtures("assist_demo")
def test_recovery_loop_runs_periodically(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api_server, "ASSIST_RECOVERY_INTERVAL_S", 0.05)
    with TestClient(api_server.app):
        _turn("Q-001", stale=True)  # устарел уже после старта
        turn = _only_turn()
        for _ in range(100):
            if turn.status == "done":
                break
            time.sleep(0.05)
            turn = _only_turn()
    assert (turn.status, turn.stopped) == ("done", "interrupted")


def test_lifespan_survives_recovery_failure_and_shuts_background_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def boom() -> int:
        calls.append("recover")
        raise RuntimeError("БД мигнула")

    async def shutdown(timeout: float = 5.0) -> None:
        calls.append("shutdown")

    monkeypatch.setattr(deps, "recover_assist_turns", boom)
    monkeypatch.setattr(background, "shutdown", shutdown)
    with TestClient(api_server.app) as client:
        assert client.get("/api/health").status_code == 200
    assert calls == ["recover", "shutdown"]


@pytest.mark.usefixtures("assist_demo")
async def test_turn_does_not_block_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    entered, left = threading.Event(), threading.Event()
    real_call = read_tools.call

    def slow_call(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        time.sleep(0.5)  # блокирует поток, в котором исполняется шаг
        left.set()
        return real_call(*args, **kwargs)

    monkeypatch.setattr(read_tools, "call", slow_call)
    deps.set_config(Config.load())
    transport = httpx.ASGITransport(app=api_server.app)
    with scripted_registered(script(READ, READY, ANSWER)):
        await tool("assist_turn")(
            project="demo", author="agent:test", text="что решено?",
            target_kind="question", target_ref="Q-001", wait=False,
        )  # fmt: skip
        while not entered.is_set():
            await asyncio.sleep(0.01)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            started = time.monotonic()
            response = await client.get("/api/health")
            elapsed = time.monotonic() - started
        assert response.status_code == 200
        assert not left.is_set(), "health ответил только после read-тула: цикл был заблокирован"
        assert elapsed < 0.2
        while background.active():
            await asyncio.sleep(0.01)


@pytest.mark.usefixtures("assist_demo")
def test_recover_skips_project_without_db(tmp_path: Any) -> None:
    """Проект реестра без БД пропускается и файл БД не создаётся."""
    cfg = Config.load()
    ghost = tmp_path / "ghost"
    ghost.mkdir()
    cfg.add_project(ProjectEntry(name="ghost", path=str(ghost)))
    deps.set_config(Config.load())
    _turn("Q-001", stale=True)
    assert deps.recover_assist_turns() == 1
    assert not (ghost / ".cod-doc" / "state.db").exists()
