"""ASI-024: реестр фоновых задач хода и ``turn(wait=False)`` (RFC 37 §22)."""

from __future__ import annotations

import asyncio
import gc
from typing import TYPE_CHECKING

import tests.services.test_assist_turn_run as base
from cod_doc.services.assist_service import TurnTicket, background

if TYPE_CHECKING:
    import pytest
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

factory = base.factory
pid = base.pid


async def test_spawn_keeps_reference_and_logs_failure(caplog: pytest.LogCaptureFixture) -> None:
    release = asyncio.Event()

    async def boom() -> None:
        await release.wait()
        raise RuntimeError("boom-in-background")

    async def forever() -> None:
        await asyncio.Event().wait()

    background.spawn(boom(), name="boom")  # вызывающий ссылку не хранит
    gc.collect()
    assert background.active() == 1
    with caplog.at_level("ERROR"):
        release.set()
        await asyncio.sleep(0.01)
        gc.collect()
    assert background.active() == 0
    assert "boom-in-background" in caplog.text and "never retrieved" not in caplog.text

    caplog.clear()
    hung = background.spawn(forever(), name="hung")
    with caplog.at_level("ERROR"):
        await background.shutdown(1.0)
    assert hung.cancelled() and background.active() == 0
    assert not caplog.records  # отмена — не ошибка
    await background.shutdown(1.0)  # пустой реестр — не ошибка


async def test_spawned_turn_survives_request_scope(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    async def request() -> TurnTicket:
        ticket = await base._turn(factory, pid, base._script(base.READY, base.ANSWER), wait=False)
        assert isinstance(ticket, TurnTicket)
        return ticket

    ticket = await asyncio.create_task(request())  # корутина запроса завершилась
    assert background.active() == 1
    async with asyncio.timeout(5):
        while background.active():
            await asyncio.sleep(0.01)
    row = base._row(factory)
    assert (row.row_id, row.status, row.stopped) == (ticket.turn_id, "done", "answered")
