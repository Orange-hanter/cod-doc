"""Концентратор чанков хода (RFC 37, ASI-082): блоки ответа подписчикам SSE, в памяти процесса.

Не ``event_bus``: §16.4 запрещает содержимое реплик в событиях ``/ws``, а лента проекта —
широковещание всем его участникам. Ход, исполняемый другим процессом (MCP, CLI), публикует
в свой концентратор: веб его не видит и показывает итог прежним путём. Только stdlib.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from .protocol import StreamEvent

__all__ = ["Subscription", "TurnKey", "close", "open", "publish", "subscribe", "subscribers"]

TurnKey = tuple[int, int]  # (project_id, turn_id)
_QUEUE_MAXSIZE: Final = 256
#: Уже выданное ходом: поздний подписчик получает его первым, а не ответ с середины.
_HISTORY: Final = 64


@dataclass(slots=True)
class _Hub:
    history: deque[StreamEvent] = field(default_factory=lambda: deque(maxlen=_HISTORY))
    queues: set[asyncio.Queue[StreamEvent]] = field(default_factory=set)


_HUBS: dict[TurnKey, _Hub] = {}


def _put(queue: asyncio.Queue[StreamEvent], event: StreamEvent) -> None:
    try:
        queue.put_nowait(event)
    except asyncio.QueueFull:  # медленный подписчик: вытеснить старейшее, как в event_bus
        with contextlib.suppress(asyncio.QueueEmpty):
            queue.get_nowait()
        queue.put_nowait(event)


def open(key: TurnKey) -> None:
    _HUBS.setdefault(key, _Hub())


def publish(key: TurnKey, event: StreamEvent) -> None:
    hub = _HUBS.get(key)
    if hub is None:
        return
    if event.kind == "reset":  # показанное отменено: позднему подписчику его не отдавать
        hub.history.clear()
    else:
        hub.history.append(event)
    for queue in hub.queues:
        _put(queue, event)


def close(key: TurnKey) -> None:
    """Ход завершён: подписчики дочитывают очередь, и их итерация заканчивается."""
    hub = _HUBS.pop(key, None)
    for queue in hub.queues if hub is not None else ():
        queue.shutdown()


def subscribers(key: TurnKey) -> int:
    hub = _HUBS.get(key)
    return len(hub.queues) if hub is not None else 0


class Subscription:
    """``async with subscribe(key) as sub: async for ev in sub``; неизвестный ход — пусто.

    ``__anext__`` можно ждать под таймаутом: отмена ``Queue.get`` событие не теряет.
    """

    def __init__(self, key: TurnKey) -> None:
        self._hub = _HUBS.get(key)
        self._queue: asyncio.Queue[StreamEvent] = asyncio.Queue(maxsize=_QUEUE_MAXSIZE)
        if self._hub is None:
            self._queue.shutdown()
            return
        for event in self._hub.history:
            self._queue.put_nowait(event)
        self._hub.queues.add(self._queue)

    async def __aenter__(self) -> Subscription:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._hub is not None:
            self._hub.queues.discard(self._queue)
        self._queue.shutdown(immediate=True)

    def __aiter__(self) -> Subscription:
        return self

    async def __anext__(self) -> StreamEvent:
        try:
            return await self._queue.get()
        except asyncio.QueueShutDown:
            raise StopAsyncIteration from None


def subscribe(key: TurnKey) -> Subscription:
    return Subscription(key)
