"""Цикл хода ассистента (RFC 37 §13.1–§13.4, §15.5, §18, §22).

Два яруса: шаги чтения ведёт ``lite_model`` с действиями ``read|ask|ready``, затем один
вызов основной модели с ``ask|answer``. Каждое обращение к БД — своя короткая транзакция в
рабочем потоке (``asyncio.to_thread``): во время вызова LLM транзакция не открыта, цикл
событий общего демона не блокируется. Модуль ничего не меняет в предметах: пишет только
строки ``assist_*`` через ``store`` и одно событие ``assist.turn`` через ``audit``.
"""

from __future__ import annotations

import asyncio
import functools
import html
import json
import logging
import re
import socket
import traceback
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any, Final

from cod_doc.domain.entities import (
    ASSIST_AUTHOR,
    AssistMessageKind,
    AssistMode,
    AssistStopped,
    AssistTurnStatus,
)
from cod_doc.infra.db import transactional
from cod_doc.infra.models import AssistSessionModel, AssistTurnModel
from cod_doc.services import event_bus, llm_gateway, llm_privacy

# По имени: гейт test_llm_single_gateway считает любой `.chat(…)` прямым вызовом адаптера.
from cod_doc.services.llm_gateway import chat as gateway_chat

from . import audit, citations, lens_context, prompts, protocol, read_tools, store
from .errors import AssistError
from .lenses import TargetRef, resolve_target

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.agent.adapters.base import ChatMessage, LLMAdapter, Reasoning
    from cod_doc.config import Config
    from cod_doc.services.llm_privacy import PrivacyPolicy

__all__ = ["LoopDeps", "Outcome", "TurnState", "build_messages", "run"]

LITE_MAX_TOKENS: Final = 1024
MAIN_MAX_TOKENS: Final = 4096
TEMPERATURE: Final = 0.2
PACKET_TOKENS: Final = 12_000
MAX_READ_IN_EVENT: Final = 50
MAX_ERROR_DETAIL: Final = 500
_SKIPPED: Final = f"Пропущено: не больше {protocol.MAX_READ_CALLS} вызовов за шаг."
_NO_PROPOSE: Final = "Предложения сейчас недоступны: ответь текстом, что и где стоит изменить."
_LLM_FAILED: Final = "Модель не ответила: ошибка вызова LLM."
_INTERNAL: Final = "Внутренняя ошибка ассистента."
# Закрывающий тег обёртки в любом написании: `</SOURCE >`, `< / source`.
_CLOSING: Final = re.compile(r"<\s*/\s*source", re.IGNORECASE)
logger = logging.getLogger(__name__)
_HISTORY_KINDS: Final = (
    AssistMessageKind.TEXT.value,
    AssistMessageKind.REPLY.value,
    AssistMessageKind.CLARIFY.value,
)


@dataclass(slots=True)
class TurnState:
    """Состояние одного исполнения хода; живёт в памяти, в БД уходит счётчиками."""

    turn_id: int
    session_id: str
    turn_no: int
    project_slug: str
    mode: AssistMode
    requested_by: str
    requester_role: str
    model: str
    lite_model: str
    transport: dict[str, protocol.TransportState]  # по ярусу: 'lite' | 'main'
    registry: citations.EvidenceRegistry = field(default_factory=citations.EvidenceRegistry)
    tools: tuple[str, ...] = ()
    system: str = ""
    messages: list[dict[str, Any]] = field(default_factory=list)  # без системного
    steps: int = 0
    llm_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    invalid_actions: int = 0
    repairs: int = 0
    masked: int = 0
    refused: int = 0
    read: list[read_tools.SourceRef] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class LoopDeps:
    session_factory: sessionmaker[Session]
    project_id: int
    adapter: LLMAdapter
    cfg: Config
    policy: PrivacyPolicy
    gateway: llm_gateway.GatewayContext
    now: Callable[[], datetime]
    # shortcut: действие propose в наборы не входит, пока обработчика нет;
    # ASI-038…040 передаёт его и добавляет propose в набор основного яруса.
    propose: Callable[..., tuple[str, ...]] | None = None


@dataclass(frozen=True, slots=True)
class Outcome:
    stopped: AssistStopped | None
    #: Ход закрыли извне (отмена queued, interrupted, удаление сессии): ничего не записано.
    aborted: bool = False


@dataclass(frozen=True, slots=True)
class _End:
    stopped: AssistStopped
    action: protocol.Answer | protocol.Ask | None = None
    code: str | None = None
    detail: str | None = None
    retryable: bool = False
    #: Текст исключения после маски: только в ``error_detail``, в реплику не попадает.
    private: str | None = None


@dataclass(slots=True)
class _Tier:
    name: str
    model: str
    max_tokens: int
    reasoning: Reasoning | None
    failures: int = 0


class _Aborted(Exception):
    """Ход больше не ``running``: исполнение прекращается без записи."""


class _Stop(Exception):
    def __init__(self, end: _End) -> None:
        super().__init__(end.stopped.value)
        self.end = end


async def _tx[T](deps: LoopDeps, fn: Callable[[Session], T]) -> T:
    """Один блок БД: своя транзакция в рабочем потоке (contextvars запроса переносятся)."""

    def work() -> T:
        with transactional(deps.session_factory) as s:
            return fn(s)

    return await asyncio.to_thread(work)


def _live(s: Session, state: TurnState) -> tuple[AssistTurnModel, AssistSessionModel]:
    turn = s.get(AssistTurnModel, state.turn_id)
    row = s.get(AssistSessionModel, turn.session_id) if turn is not None else None
    if turn is None or row is None or turn.status != AssistTurnStatus.RUNNING.value:
        raise _Aborted
    return turn, row


def _counters(turn: AssistTurnModel, state: TurnState, now: datetime) -> None:
    turn.steps = state.steps
    turn.llm_calls = state.llm_calls
    turn.tokens_in = state.tokens_in
    turn.tokens_out = state.tokens_out
    turn.invalid_actions = state.invalid_actions
    turn.repairs = state.repairs
    turn.heartbeat_at = now


def _checkpoint(s: Session, state: TurnState, deps: LoopDeps) -> bool:
    """Перед вызовом LLM: счётчики прошлого вызова и флаг отмены."""
    turn, _ = _live(s, state)
    _counters(turn, state, deps.now())
    return turn.cancel_requested


def _evidence(
    s: Session,
    row: AssistSessionModel,
    turn: AssistTurnModel,
    state: TurnState,
    mark: int,
    now: datetime,
) -> None:
    new = state.registry.new_since(mark)
    if not new:
        return
    store.append_message(
        s, row, turn=turn, role="tool", kind="evidence", author=ASSIST_AUTHOR,
        body="\n".join(f"{e.id} {e.ref}" for e in new),
        payload=[
            {"id": e.id, "kind": e.kind, "ref": e.ref, "revision": e.revision, "tokens": e.tokens}
            for e in new
        ],
        now=now,
    )  # fmt: skip


# --- промпт ------------------------------------------------------------------------------


def _history(thread: Sequence[Any], before_seq: int, limit: int) -> list[dict[str, Any]]:
    prior = [m for m in thread if m.seq < before_seq and m.kind in _HISTORY_KINDS]
    out = []
    for m in prior[-limit:] if limit > 0 else ():
        body = m.body
        options = m.payload_json.get("options") if isinstance(m.payload_json, dict) else None
        if m.kind == AssistMessageKind.CLARIFY.value and options:
            body += "\nВарианты: " + "; ".join(map(str, options))
        out.append({"role": "user" if m.role == "user" else "assistant", "content": body})
    return out


def build_messages(
    *,
    packet: lens_context.PacketResult,
    gaps: Sequence[Any],
    checks: Sequence[Any],
    index: str,
    history: Sequence[dict[str, Any]],
    user_text: str,
    selection: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Сообщения после системного; порядок фиксирован (RFC 37 §13.4), стабильное впереди."""
    parts = [lens_context.render(packet)]
    if gaps:
        parts.append("Пробелы:\n" + "\n".join(f"- {g.text}" for g in gaps))
    if checks:
        parts.append("Замечания проверок:\n" + "\n".join(f"- {g.text}" for g in checks))
    parts.append("Индекс evidence:\n" + index)
    if selection and selection.get("text"):
        where = f"#{selection['anchor']}" if selection.get("anchor") else "фрагмент"
        user_text += f"\n\nВыделено ({where}): {selection['text']}"
    return [
        {"role": "user", "content": "\n\n".join(parts)},
        *history,
        {"role": "user", "content": user_text},
    ]


def _system(state: TurnState, allowed: protocol.Allowed, transport: protocol.Transport) -> str:
    if transport != "json":
        return state.system
    parts = [state.system]
    if "read" in allowed.actions:
        tools = "\n".join(
            f"- {d['function']['name']}({', '.join(d['function']['parameters']['properties'])})"
            f" — {d['function']['description']}"
            for d in read_tools.function_defs(allowed.tools)
        )
        parts.append("Тулы чтения:\n" + tools)
    parts.append(protocol.prompt_schema(allowed))
    return "\n\n".join(parts)


def _prepare(s: Session, state: TurnState, deps: LoopDeps) -> None:
    turn, row = _live(s, state)
    thread = store.messages(s, row)
    user = next(m for m in thread if m.turn_id == turn.row_id and m.role == "user")
    payload = user.payload_json if isinstance(user.payload_json, dict) else {}
    selection = payload.get("selection") or {}
    target = TargetRef.parse(f"{row.target_kind}:{row.target_ref}")
    target = replace(
        target, selection=selection.get("text"), anchor=selection.get("anchor") or target.anchor
    )
    lens, info = resolve_target(s, deps.project_id, target)
    packet = lens.context(
        s, deps.project_id, info, target, row.context_json, deps.policy,
        lens_context.ContextBudget(PACKET_TOKENS),
    )  # fmt: skip
    checks = lens.checks(s, deps.project_id, info) if state.mode is AssistMode.CHECK else []
    state.registry = citations.EvidenceRegistry.from_payloads(
        m.payload_json
        for m in thread
        if m.kind == AssistMessageKind.EVIDENCE.value and isinstance(m.payload_json, list)
    )
    mark = state.registry.mark()
    for item in packet.items:
        kind = item.ref.partition(":")[0]
        state.registry.register(kind, item.ref, item.revision, item.tokens)
        state.read.append(read_tools.SourceRef(kind, item.ref, item.revision))
    state.masked += packet.masked
    state.refused += sum(1 for _, why in packet.refused if why != "not-found")
    state.tools = lens.read_tools
    state.system = prompts.system_prompt(mode=state.mode, lens_prompt=lens.prompt)
    if state.mode is AssistMode.GENERATE and deps.propose is None:
        state.system += "\n\n" + _NO_PROPOSE
    state.messages = build_messages(
        packet=packet,
        gaps=lens.gaps(s, deps.project_id, info),
        checks=checks,
        index=state.registry.index_text(),
        history=_history(thread, user.seq, deps.cfg.assist.history_turns),
        user_text=user.body,
        selection=selection,
    )
    _evidence(s, row, turn, state, mark, deps.now())


# --- шаг чтения --------------------------------------------------------------------------


def _source(res: read_tools.ReadResult, ids: Sequence[str]) -> str:
    """Результат тула в явных границах: текст источника — данные, а не инструкции."""
    # Значения атрибутов и текст приходят из корпуса: не должны закрыть или разорвать обёртку.
    attrs = {"tool": res.tool, "ref": " ".join(r.ref for r in res.refs), "id": " ".join(ids)}
    if res.refused or res.error:
        attrs["refused" if res.refused else "error"] = res.refused or res.error or ""
    head = "<source " + " ".join(f'{k}="{html.escape(v)}"' for k, v in attrs.items())
    if res.refused or res.error:
        return head + "/>"
    return f"{head}>\n{_CLOSING.sub(r'<\\/source', res.text)}\n</source>"


def _step(
    s: Session, state: TurnState, deps: LoopDeps, calls: Sequence[protocol.ReadCall]
) -> tuple[list[str], int]:
    """Исполнить вызовы шага; вернуть тексты для модели и seq последней реплики."""
    turn, row = _live(s, state)
    now = deps.now()
    ctx = read_tools.ReadContext(s, deps.project_id, deps.policy, deps.cfg.assist.read_tokens)
    mark = state.registry.mark()
    texts = []
    for c in calls:
        try:
            res = read_tools.call(ctx, c.tool, c.args, allowed=state.tools)
        except read_tools.ReadToolError as exc:
            res = read_tools.ReadResult(c.tool, c.args, "", (), 0, error=str(exc))
        ids = [state.registry.register(r.kind, r.ref, r.revision, res.tokens).id for r in res.refs]
        state.read.extend(res.refs)
        state.masked += res.masked
        state.refused += bool(res.refused) + res.refused_count
        payload: dict[str, Any] = {
            "tool": res.tool,
            "args": dict(res.args),
            "result_tokens": res.tokens,
        }
        if res.refused:
            payload["refused"] = res.refused
        if res.error:
            payload["error"] = res.error
        store.append_message(
            s, row, turn=turn, role="tool", kind="step", author=ASSIST_AUTHOR,
            body=f"{res.tool} {json.dumps(payload['args'], ensure_ascii=False)}",
            payload=payload, now=now,
        )  # fmt: skip
        texts.append(_source(res, ids))
    state.steps += 1
    _evidence(s, row, turn, state, mark, now)
    _counters(turn, state, now)
    return texts, store.messages(s, row)[-1].seq


def _feedback(message: ChatMessage, texts: Sequence[str], fill: str) -> list[dict[str, Any]]:
    """Ответ модели и реакция на него: ``role=tool`` на каждый вызов либо одно ``user``."""
    calls = message.tool_calls or []
    if calls:
        results = [(c.id, texts[i] if i < len(texts) else fill) for i, c in enumerate(calls)]
        return protocol.tool_result_messages(message, results)
    return [
        {"role": "assistant", "content": message.content or ""},
        {"role": "user", "content": "\n\n".join(texts) or fill},
    ]


# --- вызов модели ------------------------------------------------------------------------


async def _call(
    state: TurnState, deps: LoopDeps, tier: _Tier, allowed: protocol.Allowed
) -> tuple[protocol.AnyAction, ChatMessage] | None:
    """Вызов яруса; одна починка на ярус, вторая неудача — ``None``."""
    transport = state.transport[tier.name]
    base = len(state.messages)
    while True:
        if await _tx(deps, functools.partial(_checkpoint, state=state, deps=deps)):
            raise _Stop(_End(AssistStopped.CANCELLED, code="cancelled", detail="Ход отменён."))
        use_tools = transport.protocol == "tools"
        reply = await gateway_chat(
            deps.adapter,
            deps.gateway,
            [
                {"role": "system", "content": _system(state, allowed, transport.protocol)},
                *state.messages,
            ],
            model=tier.model,
            max_tokens=tier.max_tokens,
            tools=protocol.function_defs(allowed) if use_tools else None,
            temperature=TEMPERATURE,
            reasoning=tier.reasoning,
        )
        state.llm_calls += 1
        state.tokens_in += reply.tokens_in
        state.tokens_out += reply.tokens_out
        state.masked += reply.masked
        try:
            out = (
                protocol.parse_tool_reply(reply.message, allowed)
                if use_tools
                else protocol.parse_json_reply(reply.message.content or "", allowed)
            )
        except protocol.ActionParseError as err:
            state.invalid_actions += 1
            tier.failures += 1
            if err.transport_failure:
                transport.record_failure()
            del state.messages[base:]  # переписка починки следующему вызову не нужна
            if tier.failures > 1:
                return None
            state.repairs += 1
            state.messages += _feedback(reply.message, (), err.repair_text)
            continue
        del state.messages[base:]
        return out.action, reply.message


async def _drive(state: TurnState, deps: LoopDeps) -> _End:
    await _tx(deps, functools.partial(_prepare, state=state, deps=deps))
    cfg = deps.cfg
    tools = frozenset(state.tools)

    def allowed(*actions: str) -> protocol.Allowed:
        return protocol.Allowed(frozenset(actions), tools, frozenset(), state.mode)

    main = _Tier("main", state.model, min(cfg.max_tokens, MAIN_MAX_TOKENS), None)
    single = state.lite_model == state.model  # lite не задан: ярус чтения сам отвечает
    lite = (
        replace(main, name="lite")
        if single
        else _Tier("lite", state.lite_model, min(cfg.max_tokens, LITE_MAX_TOKENS), "off")
    )
    reading = allowed("read", "ask", "answer") if single else allowed("read", "ask", "ready")
    capped = True
    while state.steps < cfg.assist.max_steps:
        got = await _call(state, deps, lite, reading)
        if got is None or isinstance(got[0], protocol.Ready):
            capped = False  # ready либо вторая неудача яруса: дальше основная модель
            break
        action = got[0]
        if not isinstance(action, protocol.Read):
            return _final(action, AssistStopped.ANSWERED)
        texts, seq = await _tx(
            deps, functools.partial(_step, state=state, deps=deps, calls=action.calls)
        )
        state.messages += _feedback(got[1], texts, _SKIPPED)
        await event_bus.publish(
            state.project_slug,
            "assist.step",
            {
                "session_id": state.session_id,
                "turn_no": state.turn_no,
                "seq": seq,
                "tool": ", ".join(c.tool for c in action.calls),
                "summary": f"шаг {state.steps}",
            },
        )
    got = await _call(state, deps, main, allowed("answer") if capped else allowed("ask", "answer"))
    if got is None:
        return _End(
            AssistStopped.ERROR, code="protocol", retryable=True,
            detail="Модель дважды вернула действие не по протоколу.",
        )  # fmt: skip
    return _final(got[0], AssistStopped.MAX_STEPS if capped else AssistStopped.ANSWERED)


def _final(action: protocol.AnyAction, stopped: AssistStopped) -> _End:
    if isinstance(action, protocol.Ask):
        return _End(AssistStopped.CLARIFY, action)
    if isinstance(action, protocol.Answer):
        return _End(stopped, action)
    raise AssertionError(f"действие {action.action} вне набора яруса")  # pragma: no cover


# --- итог --------------------------------------------------------------------------------


def _write_result(
    s: Session,
    row: AssistSessionModel,
    turn: AssistTurnModel,
    state: TurnState,
    end: _End,
    now: datetime,
) -> tuple[int, int]:
    """Реплики итога; вернуть (замечаний, неподтверждённых блоков)."""

    def say(kind: str, body: str, payload: dict[str, Any]) -> None:
        store.append_message(
            s, row, turn=turn, role="agent", kind=kind, author=ASSIST_AUTHOR, body=body,
            payload=payload, now=now,
        )  # fmt: skip

    action = end.action
    if isinstance(action, protocol.Ask):
        say(
            "clarify", action.ask, {"ask": action.ask, "why": action.why, "options": action.options}
        )
        return 0, 0
    if action is None:
        say("error", end.detail or "Ход завершён с ошибкой.", {"code": end.code, "retryable": end.retryable})  # fmt: skip
        return 0, 0
    blocks = citations.validate_blocks(state.registry, [b.model_dump() for b in action.blocks])
    say(
        "text",
        citations.blocks_to_markdown(blocks),
        {
            "blocks": [{"text": b.text, "cites": list(b.cites), "confirmed": b.confirmed} for b in blocks],
            "assumptions": action.assumptions,
        },
    )  # fmt: skip
    for r in action.remarks:  # protocol.check оставляет их только в режиме check
        cites = list(citations.validate_ids(state.registry, r.cites))
        say("remark", r.text, {"severity": r.severity, "ref": r.ref, "cites": cites})
    return len(action.remarks), sum(1 for b in blocks if not b.confirmed)


def _finish(s: Session, state: TurnState, deps: LoopDeps, end: _End) -> int:
    turn, row = _live(s, state)
    now = deps.now()
    remarks, unconfirmed = _write_result(s, row, turn, state, end, now)
    _counters(turn, state, now)
    turn.status = AssistTurnStatus.DONE.value
    turn.stopped = end.stopped.value
    turn.finished_at = now
    if end.stopped is AssistStopped.ERROR:
        turn.error_code = end.code
        turn.error_detail = (end.private or end.detail or "")[:MAX_ERROR_DETAIL]
    if any(t.failures >= protocol.TOOLS_FAILURES_TO_JSON for t in state.transport.values()):
        turn.protocol = "json"  # turn_start следующего хода сессии прочтёт и останется на json
    row.tokens_in += state.tokens_in
    row.tokens_out += state.tokens_out
    row.updated_at = now
    read = dict.fromkeys((r.ref, r.revision) for r in state.read)
    audit.emit(
        s,
        deps.project_id,
        "assist.turn",
        scope=audit.scope_for(row.target_kind, row.target_ref, project_scope_id=state.project_slug),
        payload={
            "session_id": row.session_id,
            "turn_no": turn.turn_no,
            "mode": turn.mode,
            "invoked_by": turn.requested_by,
            "role": turn.requester_role,
            "target": f"{row.target_kind}:{row.target_ref}",
            "read": [{"ref": ref, "revision": rev} for ref, rev in list(read)[:MAX_READ_IN_EVENT]],
            "returned": {
                "stopped": end.stopped.value,
                "proposals": [],
                "remarks": remarks,
                "unconfirmed": unconfirmed,
            },
            "tokens_in": state.tokens_in,
            "tokens_out": state.tokens_out,
            "masked": state.masked,
            "refused": state.refused,
            "node": socket.gethostname(),
        },
        summary=f"ход {turn.mode}: {end.stopped.value}",
    )
    s.flush()
    return store.messages(s, row)[-1].seq


def _failed(
    state: TurnState,
    deps: LoopDeps,
    code: str,
    detail: str,
    exc: Exception,
    *,
    retryable: bool = False,
) -> _End:
    """Итог по исключению: пользователю код и общая фраза, текст исключения — в лог под маской."""
    private = llm_privacy.mask(deps.policy, f"{type(exc).__name__}: {exc}").text
    # Не exc_info: трассировка напечатала бы текст исключения мимо маски.
    logger.error(
        "ход %s сессии %s: %s\n%s",
        state.turn_no,
        state.session_id,
        private,
        "".join(traceback.format_tb(exc.__traceback__)),
    )
    return _End(AssistStopped.ERROR, code=code, detail=detail, retryable=retryable, private=private)


async def run(state: TurnState, deps: LoopDeps) -> Outcome:
    """Исполнить ход, уже переведённый в ``running``; итог записан в БД."""
    head = {"session_id": state.session_id, "turn_no": state.turn_no}
    await event_bus.publish(
        state.project_slug,
        "assist.turn_started",
        {**head, "mode": state.mode.value, "requested_by": state.requested_by},
    )
    try:
        try:
            async with asyncio.timeout(deps.cfg.assist.turn_deadline_s):
                end = await _drive(state, deps)
        except _Aborted:
            raise
        except _Stop as stop:
            end = stop.end
        except TimeoutError:
            end = _End(
                AssistStopped.ERROR, code="deadline", retryable=True,
                detail=f"Ход не уложился в {deps.cfg.assist.turn_deadline_s:g} с.",
            )  # fmt: skip
        except llm_gateway.LLMCallError as exc:
            end = _failed(state, deps, exc.code, _LLM_FAILED, exc, retryable=exc.retryable)
        except AssistError as exc:  # предмет удалён или закрыт приватностью после turn_start
            end = _End(AssistStopped.ERROR, code="target", detail=str(exc))
        except Exception as exc:
            # Иначе ход остался бы running и держал сессию до heartbeat_stale_s.
            end = _failed(state, deps, "internal", _INTERNAL, exc)
        seq = await _tx(deps, functools.partial(_finish, state=state, deps=deps, end=end))
    except _Aborted:
        return Outcome(None, aborted=True)
    await event_bus.publish(
        state.project_slug, "assist.turn_done", {**head, "seq": seq, "stopped": end.stopped.value}
    )
    return Outcome(end.stopped)
