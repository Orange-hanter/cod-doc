"""ASI-024: остановки хода — budget, cancelled, interrupted; heartbeat и учёт расхода (RFC 37 §18, §22)."""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

import tests.services.test_assist_turn_run as base
from cod_doc.domain.entities import AssistMode, AssistTurnStatus
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import transactional
from cod_doc.infra.models import AssistMessageModel, AssistSessionModel, AssistTurnModel
from cod_doc.services import llm_spend, question_service
from cod_doc.services.assist_service import (
    TargetRef,
    cancel,
    read_tools,
    recover_interrupted,
    turn_run,
    turn_start,
    turns,
)
from tests._json import as_json
from tests._scripted_adapter import (
    ScriptedAdapter,
    cut,
    hang,
    json_action,
    raise_status,
    text,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.agent.adapters.base import ChatResponse
    from cod_doc.config import Config

factory = base.factory
pid = base.pid
_turn, _row, _kinds, _events, _script = (
    base._turn,
    base._row,
    base._kinds,
    base._events,
    base._script,
)
READ_Q2, READY, ANSWER, ASK, WRITER, Q1, Q2 = (
    base.READ_Q2, base.READY, base.ANSWER, base.ASK, base.WRITER, base.Q1, base.Q2,
)  # fmt: skip
NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
ALICE = "human:alice"


def _budget_cfg() -> Config:
    cfg = base._cfg()
    cfg.assist.budget.tokens_per_turn = 1000
    cfg.assist.budget.reserve = 400
    return cfg


def _start(
    factory: sessionmaker[Session], pid: ProjectId, target: TargetRef = Q1, **kw: Any
) -> Any:
    with transactional(factory) as s:
        return turn_start(
            s, pid, text="Что решено?", mode=AssistMode.DISCUSS, caller=WRITER, target=target,
            cfg=base._cfg(), **kw,
        )  # fmt: skip


def _db_kinds(factory: sessionmaker[Session]) -> list[str]:
    with transactional(factory) as s:
        return list(s.scalars(select(AssistMessageModel.kind).order_by(AssistMessageModel.seq)))


async def _until(cond: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not cond():
            await asyncio.sleep(0.01)


def _spend_then(
    factory: sessionmaker[Session], pid: ProjectId, actor: str, tokens: int, then: ChatResponse
) -> Callable[[], Awaitable[ChatResponse]]:
    """Шаг сценария: пока идёт вызов LLM, другой процесс записал расход в ``llm_spend``."""

    async def _step() -> ChatResponse:
        with transactional(factory) as s:
            llm_spend.record(s, pid, bucket="assist", actor=actor, tokens_in=tokens, tokens_out=0)
        return then

    return _step


async def test_turn_budget_stops_before_next_call(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    adapter = _script(json_action(READ_Q2, usage=(700, 0)), READY, ANSWER)
    res = await _turn(factory, pid, adapter, cfg=_budget_cfg())
    assert (res.stopped, len(adapter.calls)) == ("budget", 1)
    # прочитанное до остановки сохранено
    assert _kinds(res) == ["text", "evidence", "step", "evidence", "error"]
    assert res.messages[-1].payload == {"code": "budget", "scope": "turn", "retryable": False}
    row = _row(factory)
    assert (row.status, row.stopped, row.tokens_in, row.error_code) == ("done", "budget", 700, None)


async def test_max_tokens_is_capped_by_turn_budget_left(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    adapter = _script(json_action(READ_Q2, usage=(500, 0)), READY, ANSWER)
    res = await _turn(factory, pid, adapter, cfg=_budget_cfg())
    # остаток 1000 → 500 → 380 (< reserve): третий вызов не состоялся
    assert [c["max_tokens"] for c in adapter.calls] == [1000, 500]
    assert res.stopped == "budget"


@pytest.mark.parametrize(
    ("actor", "tokens", "scope"),
    [(ALICE, 1_000_000 - 300, "member"), ("human:bob", 2_000_000 - 300, "project")],
)
async def test_member_and_project_budget_stop_mid_turn(
    factory: sessionmaker[Session], pid: ProjectId, actor: str, tokens: int, scope: str
) -> None:
    first = _spend_then(factory, pid, actor, tokens, json_action(READ_Q2))
    adapter = ScriptedAdapter([first, json_action(READY), json_action(ANSWER)])
    res = await _turn(factory, pid, adapter)
    assert (res.stopped, len(adapter.calls)) == ("budget", 1)
    payload = as_json(dict(as_json(res.messages[-1].payload)))
    assert datetime.fromisoformat(payload.pop("resets_at")) == res.budget_left.resets_at
    assert payload == {"code": "budget", "scope": scope, "retryable": False}
    assert "step" in _kinds(res)


@pytest.mark.parametrize(
    "stopped", ["answered", "clarify", "max_steps", "budget", "error", "cancelled", "interrupted"]
)
async def test_every_stopped_value_is_reachable(
    factory: sessionmaker[Session], pid: ProjectId, stopped: str
) -> None:
    if stopped == "interrupted":
        _start(factory, pid, now=NOW - timedelta(seconds=500))
        with transactional(factory) as s:
            assert recover_interrupted(s, cfg=base._cfg(), now=NOW) == 1
    elif stopped == "cancelled":
        ticket = _start(factory, pid)
        with transactional(factory) as s:
            assert cancel(s, pid, ticket.session_id, 1, caller=WRITER, cfg=base._cfg())
        await turn_run(factory, pid, ticket.turn_id, adapter=_script(), cfg=base._cfg())
    else:
        cases: dict[str, tuple[list[Any], Any]] = {
            "answered": ([READY, ANSWER], base._cfg()),
            "clarify": ([ASK], base._cfg()),
            "max_steps": ([READ_Q2, ANSWER], base._cfg(max_steps=1)),
            "budget": ([json_action(READ_Q2, usage=(700, 0))], _budget_cfg()),
            "error": ([raise_status(500)], base._cfg()),
        }
        script, cfg = cases[stopped]
        await _turn(factory, pid, _script(*script), cfg=cfg)
    row = _row(factory)
    assert (row.status, row.stopped) == ("done", stopped)
    assert [as_json(e.payload)["returned"]["stopped"] for e in _events(factory)] == [stopped]


@pytest.mark.parametrize("hung", [ANSWER, READ_Q2])  # отброшен и ответ, и шаг чтения
async def test_cancel_between_llm_calls(
    factory: sessionmaker[Session], pid: ProjectId, hung: dict[str, Any]
) -> None:
    release = asyncio.Event()
    first = READ_Q2 if hung is READ_Q2 else READY
    adapter = ScriptedAdapter([json_action(first), hang(release, json_action(hung))])
    task = asyncio.create_task(_turn(factory, pid, adapter))
    await _until(lambda: len(adapter.calls) == 2)
    with transactional(factory) as s:  # другая сессия БД, пока вызов LLM висит
        session_id = s.scalars(select(AssistSessionModel.session_id)).one()
        assert cancel(s, pid, session_id, 1, caller=WRITER, cfg=base._cfg())
    release.set()
    res = await task
    # ответ завершившегося вызова отброшен, его расход учтён
    done = ["step", "evidence"] if hung is READ_Q2 else []  # шаг до отмены сохранён
    assert (res.stopped, _kinds(res)) == ("cancelled", ["text", "evidence", *done, "error"])
    assert res.messages[-1].payload == {"code": "cancelled", "retryable": False}
    assert (res.tokens_in, res.tokens_out, _row(factory).llm_calls) == (200, 40, 2)
    with transactional(factory) as s:
        assert llm_spend.usage(s, pid, bucket="assist", actor=ALICE).calls == 2


async def test_heartbeat_advances_during_long_llm_call(
    factory: sessionmaker[Session], pid: ProjectId, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(turns, "HEARTBEAT_EVERY_S", 0.01)
    release = asyncio.Event()
    adapter = ScriptedAdapter([hang(release, json_action(READY)), json_action(ANSWER)])
    task = asyncio.create_task(_turn(factory, pid, adapter))
    await _until(lambda: len(adapter.calls) == 1)
    seen = _row(factory).heartbeat_at
    try:
        await _until(lambda: _row(factory).heartbeat_at != seen, timeout=3)
    finally:
        release.set()
        res = await task
    assert res.stopped == "answered"
    final = _row(factory).heartbeat_at
    await asyncio.sleep(0.05)  # тикер остановлен вместе с ходом
    assert _row(factory).heartbeat_at == final


async def test_heartbeat_survives_unexpected_error(
    factory: sessionmaker[Session], pid: ProjectId, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сбой одной отметки (не OperationalError) не останавливает тикер."""
    del pid
    calls: list[int] = []

    def flaky_factory() -> Session:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("transient")
        return factory()

    stamps = iter(NOW + timedelta(seconds=i) for i in range(1000))
    ticker = asyncio.create_task(
        turns._heartbeat(flaky_factory, 1, every_s=0.01, now=lambda: next(stamps))  # type: ignore[arg-type]
    )
    try:
        await _until(lambda: len(calls) >= 3, timeout=3)
        assert not ticker.done()
    finally:
        ticker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await ticker


def test_recover_interrupted_marks_stale_turns(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    cfg = base._cfg()
    with transactional(factory) as s:
        question_service.create(
            s, project_id=pid, title="Q-003", question="?", author=ALICE, question_id="Q-003",
            owner="alice",
        )  # fmt: skip
    running = _start(factory, pid, Q1, now=NOW - timedelta(seconds=500))
    queued = _start(factory, pid, Q2, now=NOW - timedelta(seconds=121))
    fresh = _start(factory, pid, TargetRef("question", "Q-003"), now=NOW - timedelta(seconds=119))
    with transactional(factory) as s:
        row = s.get(AssistTurnModel, running.turn_id)
        assert row is not None
        row.status, row.started_at = AssistTurnStatus.RUNNING, NOW - timedelta(seconds=400)
        row.heartbeat_at = NOW - timedelta(seconds=121)
    with transactional(factory) as s:
        assert (
            recover_interrupted(s, cfg=cfg, project_id=ProjectId(pid + 1), now=NOW) == 0
        )  # чужой проект
        assert recover_interrupted(s, cfg=cfg, project_id=pid, now=NOW) == 2
    with transactional(factory) as s:
        assert recover_interrupted(s, cfg=cfg, now=NOW) == 0
        for ticket in (running, queued):
            row = s.get(AssistTurnModel, ticket.turn_id)
            assert row is not None
            assert (row.status, row.stopped, row.finished_at is not None) == (
                "done", "interrupted", True,
            )  # fmt: skip
        untouched = s.get(AssistTurnModel, fresh.turn_id)
        assert untouched is not None and (untouched.status, untouched.stopped) == ("queued", None)
        errors = s.scalars(select(AssistMessageModel).where(AssistMessageModel.kind == "error"))
        assert sorted((m.turn_id, as_json(m.payload_json)["code"], as_json(m.payload_json)["retryable"]) for m in errors) == sorted(
            (t.turn_id, "interrupted", True) for t in (running, queued)
        )  # fmt: skip
    assert [as_json(e.payload)["returned"]["stopped"] for e in _events(factory)] == [
        "interrupted"
    ] * 2


async def test_run_after_interrupt_writes_nothing(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    release = asyncio.Event()
    adapter = ScriptedAdapter([hang(release, json_action(READ_Q2)), json_action(ANSWER)])
    task = asyncio.create_task(_turn(factory, pid, adapter))
    await _until(lambda: len(adapter.calls) == 1)
    with transactional(factory) as s:
        later = datetime.now(UTC) + timedelta(seconds=1000)
        assert recover_interrupted(s, cfg=base._cfg(), now=later) == 1
    before = _db_kinds(factory)
    release.set()
    res = await task
    assert (res.stopped, len(adapter.calls)) == ("interrupted", 1)
    assert _db_kinds(factory) == before == ["text", "evidence", "error"]
    assert len(_events(factory)) == 1


# --- риски, найденные при ASI-023 -------------------------------------------------------


async def test_spend_is_recorded_off_the_event_loop(
    factory: sessionmaker[Session], pid: ProjectId, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: list[int] = []
    record = llm_spend.record

    def spy(*args: Any, **kw: Any) -> None:
        threads.append(threading.get_ident())
        record(*args, **kw)

    monkeypatch.setattr(llm_spend, "record", spy)
    res = await _turn(factory, pid, _script(READ_Q2, READY, ANSWER))
    assert res.stopped == "answered"
    # запись на каждый вызов, и ни одна — в потоке цикла событий
    assert len(threads) == 3 and threading.get_ident() not in threads
    with transactional(factory) as s:
        spent = llm_spend.usage(s, pid, bucket="assist", actor=ALICE)
    assert (spent.calls, spent.tokens_in, spent.tokens_out) == (3, 300, 60)


async def test_deadline_waits_for_running_step_before_final_write(
    factory: sessionmaker[Session], pid: ProjectId, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Дедлайн наступает по сигналу шага, а не по часам: подготовка хода длится сколько угодно."""
    deadline_s = 61.0
    loop, real_timeout, call = asyncio.get_running_loop(), asyncio.timeout, read_tools.call
    deadlines: list[asyncio.Timeout] = []

    def spy(delay: float | None) -> asyncio.Timeout:
        timeout = real_timeout(delay)
        if delay == deadline_s:
            deadlines.append(timeout)
        return timeout

    def slow(*args: Any, **kw: Any) -> Any:
        # Блок БД шага уже идёт в рабочем потоке — теперь дедлайн.
        (deadline,) = deadlines
        loop.call_soon_threadsafe(deadline.reschedule, loop.time())
        give_up = time.monotonic() + 10
        while not deadline.expired() and time.monotonic() < give_up:
            time.sleep(0.01)
        time.sleep(0.3)  # ход, который не ждёт блока, успел бы записать итог раньше шага
        return call(*args, **kw)

    monkeypatch.setattr(asyncio, "timeout", spy)
    monkeypatch.setattr(read_tools, "call", slow)
    cfg = base._cfg(turn_deadline_s=deadline_s)
    res = await _turn(factory, pid, _script(READ_Q2, READY), cfg=cfg)
    assert res.messages[-1].payload == {"code": "deadline", "retryable": True}
    await asyncio.sleep(0.6)  # без ожидания блока шаг дописался бы сюда, после итога
    assert _db_kinds(factory) == ["text", "evidence", "step", "evidence", "error"]
    row = _row(factory)
    assert (row.status, row.stopped, row.steps) == ("done", "error", 1)


async def test_empty_reply_spend_is_counted_on_turn(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    res = await _turn(factory, pid, ScriptedAdapter([text("", usage=(50, 5))]))
    assert (res.stopped, as_json(res.messages[-1].payload)["code"]) == ("error", "empty")
    row = _row(factory)
    assert (row.llm_calls, row.tokens_in, row.tokens_out) == (1, 50, 5)
    with transactional(factory) as s:
        assert llm_spend.usage(s, pid, bucket="assist", actor=ALICE).tokens == 55


# --- ASI-043: потолки ярусов под reasoning-модели ------------------------------------------


async def test_tier_ceilings_are_config_keys_and_both_tiers_ask_reasoning_off(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    adapter = _script(READ_Q2, READY, ANSWER)
    await _turn(factory, pid, adapter)
    # дефолты под рассуждения: минимальные рассуждения glm/minimax ~1–3k токенов на вызов
    assert [c["max_tokens"] for c in adapter.calls] == [4096, 4096, 8192]
    assert [c["reasoning"] for c in adapter.calls] == ["off", "off", "off"]

    adapter = _script(READY, ANSWER)
    await _turn(factory, pid, adapter, cfg=base._cfg(lite_max_tokens=300, main_max_tokens=700))
    assert [c["max_tokens"] for c in adapter.calls] == [300, 700]

    # уровень рассуждений ярусов — из конфига (assist.main_reasoning / lite_reasoning)
    adapter = _script(READY, ANSWER)
    cfg = base._cfg(main_reasoning="medium", lite_reasoning="low")
    await _turn(factory, pid, adapter, cfg=cfg)
    assert [c["reasoning"] for c in adapter.calls] == ["low", "medium"]


async def test_length_cut_empty_reply_is_retried_once_with_double_ceiling(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    cfg = base._cfg(lite_max_tokens=300, main_max_tokens=700)
    adapter = _script(READY, cut(usage=(100, 700)), ANSWER)
    res = await _turn(factory, pid, adapter, cfg=cfg)
    assert res.stopped == "answered"
    assert [c["max_tokens"] for c in adapter.calls] == [300, 700, 1400]
    row = _row(factory)
    assert (row.llm_calls, row.tokens_out, row.error_code) == (3, 740, None)
    with transactional(factory) as s:
        assert llm_spend.usage(s, pid, bucket="assist", actor=ALICE).calls == 3

    # вторая обрезка того же вызова — ошибка хода, третьего вызова нет
    adapter = _script(READY, cut(), cut())
    res = await _turn(factory, pid, adapter, cfg=cfg)
    assert (res.stopped, as_json(res.messages[-1].payload)["code"]) == ("error", "empty")
    assert [c["max_tokens"] for c in adapter.calls] == [300, 700, 1400]
    assert _row(factory, 2).llm_calls == 3


async def test_length_cut_is_not_retried_when_turn_budget_cannot_double(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    # остаток хода после обрезки 880 < 1000: удвоить нечем
    adapter = _script(cut())
    res = await _turn(factory, pid, adapter, cfg=_budget_cfg())
    assert (res.stopped, as_json(res.messages[-1].payload)["code"]) == ("error", "empty")
    assert [c["max_tokens"] for c in adapter.calls] == [1000]
