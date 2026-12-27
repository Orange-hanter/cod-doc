"""ASI-031: демон MCP восстанавливает зависшие ходы на старте и ждёт фоновые на остановке."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select, update
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cod_doc.config import Config, ProjectEntry
from cod_doc.domain.entities import AssistMode
from cod_doc.infra.models import AssistTurnModel
from cod_doc.mcp import server
from cod_doc.services.assist_service import TargetRef, background, turn_start
from tests._assist_mcp import LOCAL, assist_demo, with_db  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def _stale_turn(s: Session, pid: ProjectId) -> None:
    turn_start(
        s, pid, text="x", mode=AssistMode.DISCUSS, caller=LOCAL,
        target=TargetRef("question", "Q-001"), cfg=Config.load(),
    )  # fmt: skip
    old = datetime.now(UTC) - timedelta(hours=1)
    s.execute(update(AssistTurnModel).values(created_at=old, heartbeat_at=old))


@pytest.mark.usefixtures("assist_demo")
def test_recover_assist_turns_closes_stale_turn() -> None:
    with_db(_stale_turn)
    assert server.recover_assist_turns() == 1
    status = with_db(lambda s, _pid: s.scalars(select(AssistTurnModel)).one())
    assert (status.status, status.stopped) == ("done", "interrupted")


def test_lifespan_recovers_on_start_and_shuts_background_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def shutdown(timeout: float = 5.0) -> None:
        calls.append("shutdown")

    monkeypatch.setattr(server, "recover_assist_turns", lambda: calls.append("recover") or 0)
    monkeypatch.setattr(background, "shutdown", shutdown)
    with TestClient(server.with_assist_lifecycle(Starlette())):
        assert calls == ["recover"]
    assert calls == ["recover", "shutdown"]


@pytest.mark.usefixtures("assist_demo")
def test_recover_skips_project_without_db(tmp_path: Path) -> None:
    """ASI-088: проект реестра без БД пропускается, файл БД старт демона не создаёт."""
    ghost = tmp_path / "ghost"
    ghost.mkdir()
    Config.load().add_project(ProjectEntry(name="ghost", path=str(ghost)))
    with_db(_stale_turn)
    assert server.recover_assist_turns() == 1
    assert not (ghost / ".cod-doc" / "state.db").exists()
