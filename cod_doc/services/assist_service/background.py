"""Реестр фоновых задач хода ассистента (RFC 37 §22): общий для веба и демона MCP.

Только stdlib. Цикл событий держит на задачи слабые ссылки — без реестра ход,
запущенный ``turn(wait=False)``, мог бы быть собран сборщиком посреди исполнения.
Ход, отменённый ``shutdown``, остаётся ``running`` и закрывается ``recover_interrupted``.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Coroutine

__all__ = ["active", "shutdown", "spawn"]

logger = logging.getLogger(__name__)
_TASKS: set[asyncio.Task[object]] = set()


def _done(task: asyncio.Task[object]) -> None:
    _TASKS.discard(task)
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.error("фоновая задача %s упала", task.get_name(), exc_info=exc)


def spawn[T](coro: Coroutine[object, None, T], *, name: str) -> asyncio.Task[T]:
    """Запустить корутину в текущем цикле; contextvars вызывающего наследуются."""
    task = asyncio.create_task(coro, name=name)
    _TASKS.add(task)
    task.add_done_callback(_done)
    return task


def active() -> int:
    return len(_TASKS)


async def shutdown(timeout: float = 5.0) -> None:
    """Отменить незавершённые задачи и ждать их не дольше ``timeout`` секунд."""
    tasks = list(_TASKS)
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.wait(tasks, timeout=timeout)
