"""Цикл хода ассистента (RFC 37 §13.1–§13.4, §15.5, §18, §22).

Два яруса: шаги чтения ведёт ``lite_model`` с действиями ``read|ask|ready``, затем один
вызов основной модели с ``ask|answer``. Каждое обращение к БД — своя короткая транзакция в
рабочем потоке (``asyncio.to_thread``): во время вызова LLM транзакция не открыта, цикл
событий общего демона не блокируется. Модуль ничего не меняет в предметах: пишет только
строки ``assist_*`` через ``store``, одно событие ``assist.turn`` через ``audit`` и запросы
approval через ``proposals`` (режим ``generate``, основной ярус: ``ask|propose|answer``).
"""

from __future__ import annotations

import asyncio
import functools
import html
import json
import logging
import re
import time
import traceback
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Final, TypedDict, cast

from cod_doc.agent.adapters.base import supports_streaming
from cod_doc.domain.entities import (
    ASSIST_AUTHOR,
    AssistAccessLevel,
    AssistMessageKind,
    AssistMode,
    AssistRequesterRole,
    AssistStopped,
    AssistTurnStatus,
)
from cod_doc.infra.db import transactional
from cod_doc.infra.models import AssistSessionModel, AssistTurnModel
from cod_doc.services import event_bus, llm_gateway, llm_privacy, llm_spend

# По имени: гейт test_llm_single_gateway считает любой `.chat(…)` прямым вызовом адаптера.
from cod_doc.services.llm_gateway import chat as gateway_chat

from . import (
    audit,
    checks,
    citations,
    lens_context,
    policy,
    prompts,
    proposals,
    protocol,
    read_tools,
    store,
    streaming,
)
from .errors import AssistError
from .lenses import TargetRef, ops_for, resolve_target

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.agent.adapters.base import (
        ChatChunk,
        ChatMessage,
        LLMAdapter,
        MessageParam,
        Reasoning,
        ToolParam,
    )
    from cod_doc.config import Config
    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonMapping, JsonObject, JsonValue
    from cod_doc.infra.models import AssistMessageModel
    from cod_doc.services.llm_privacy import PrivacyPolicy

    from .checks import Severity
    from .gaps import Gap
    from .lenses import TargetInfo
    from .policy import Limits

__all__ = ["LoopDeps", "Outcome", "TurnState", "build_messages", "run"]

TEMPERATURE: Final = 0.2
PACKET_TOKENS: Final = 12_000
MAX_READ_IN_EVENT: Final = 50
MAX_ERROR_DETAIL: Final = 500
#: Как часто поток перечитывает флаг отмены (первый чанк — всегда).
CANCEL_CHECK_S: Final = 0.5
_SKIPPED: Final = f"Пропущено: не больше {protocol.MAX_READ_CALLS} вызовов за шаг."
_NO_PROPOSE: Final = "Предложения сейчас недоступны: ответь текстом, что и где стоит изменить."
_OPS: Final = "Операции этого хода (args; в [скобках] — необязательные):\n"
_REJECTED: Final = "Предложения не приняты. {}. Исправь их и верни действие целиком."
_LLM_FAILED: Final = "Модель не ответила: ошибка вызова LLM."
_INTERNAL: Final = "Внутренняя ошибка ассистента."
# Закрывающий тег обёртки в любом написании: `</SOURCE >`, `< / source`.
_CLOSING: Final = re.compile(r"<\s*/\s*source", re.IGNORECASE)
logger = logging.getLogger(__name__)
#: Виды evidence, чьё имя в индексе может назвать закрытый источник.
_NAMED_KINDS: Final = frozenset({"document", "section", "code", "design"})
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
    spend_actor: str
    requester_role: AssistRequesterRole
    model: str
    lite_model: str
    transport: dict[str, protocol.TransportState]  # по ярусу: 'lite' | 'main'
    registry: citations.EvidenceRegistry = field(default_factory=citations.EvidenceRegistry)
    tools: tuple[str, ...] = ()
    #: Операции, которые модель вправе предложить; пусто вне generate.
    ops: tuple[str, ...] = ()
    target: TargetInfo | None = None
    proposed: tuple[proposals.ProposalOutcome, ...] = ()
    system: str = ""
    messages: list[MessageParam] = field(default_factory=list)  # без системного
    steps: int = 0
    llm_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    invalid_actions: int = 0
    repairs: int = 0
    masked: int = 0  # оба рубежа: первый (пакет, чтение, замечания) и шлюз
    #: Только второй рубеж — ``llm_gateway.guard_messages``: первый не оставил секрет.
    masked_guard: int = 0
    refused: int = 0
    #: Детерминированные замечания режима check, записанные до LLM.
    remarks: int = 0
    read: list[read_tools.SourceRef] = field(default_factory=list)
    #: Всё, что модель видела в ходе: пишется в ``sources`` реплик модели (ASI-089).
    sources: list[str] = field(default_factory=list)
    #: Расход завершившихся вызовов: шлюз кладёт сюда из цикла событий, ``_settle`` пишет.
    spent: list[llm_spend.Usage] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class LoopDeps:
    session_factory: sessionmaker[Session]
    project_id: ProjectId
    adapter: LLMAdapter
    cfg: Config
    policy: PrivacyPolicy
    gateway: llm_gateway.GatewayContext
    now: Callable[[], datetime]
    limits: Limits
    #: ``llm_spend.recorder``: своя транзакция с коммитом, зовётся в рабочем потоке.
    record_spend: Callable[[llm_spend.Usage], None]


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
    #: Поля payload реплики ``error`` сверх кода (область и сброс лимита).
    extra: JsonMapping = field(default_factory=dict)


_CANCELLED: Final = _End(AssistStopped.CANCELLED, code="cancelled", detail="Ход отменён.")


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

    block = asyncio.ensure_future(asyncio.to_thread(work))
    try:
        return await asyncio.shield(block)
    except asyncio.CancelledError:
        # Дедлайн хода: поток не прервать. Без ожидания блок дописал бы шаг после итога.
        await asyncio.wait([block])
        if not block.cancelled():
            block.exception()  # итог блока уже не нужен: забрать, чтобы не шумел
        raise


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


def _turn_left(state: TurnState, deps: LoopDeps) -> int:
    return deps.limits.tokens_per_turn - state.tokens_in - state.tokens_out


def _checkpoint(s: Session, state: TurnState, deps: LoopDeps) -> tuple[_End | None, int]:
    """Перед вызовом LLM: счётчики прошлого вызова, отмена, бюджет; вернуть остаток лимита хода."""
    turn, _ = _live(s, state)
    now = deps.now()
    _counters(turn, state, now)
    if turn.cancel_requested:
        return _CANCELLED, 0
    reserve = deps.cfg.assist.budget.reserve
    turn_left = _turn_left(state, deps)
    day = llm_spend.check(
        s, deps.project_id, bucket="assist", actor=state.spend_actor,
        project_day=deps.limits.tokens_per_day, member_day=deps.limits.tokens_per_member_day,
        now=now,
    )  # fmt: skip
    # max(…, 1): при reserve=0 вызов с max_tokens=0 провайдер отклонит
    scope = "turn" if turn_left < max(reserve, 1) else day.scope_below(reserve)
    if scope is None:
        return None, turn_left
    extra: dict[str, str] = {"scope": scope}
    if scope != "turn":  # лимит хода не сбрасывается: новый ход начнёт с нуля
        extra["resets_at"] = day.resets_at.isoformat()
    end = _End(
        AssistStopped.BUDGET, code="budget", detail=f"Исчерпан лимит токенов: {scope}.", extra=extra
    )
    return end, 0


async def _settle(state: TurnState, deps: LoopDeps) -> None:
    """Учесть завершившиеся вызовы: счётчики хода и ``llm_spend`` — запись на вызов, вне цикла."""
    while state.spent:
        used = state.spent.pop(0)
        state.llm_calls += used.calls
        state.tokens_in += used.tokens_in
        state.tokens_out += used.tokens_out
        await asyncio.to_thread(deps.record_spend, used)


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


class _CallParams(TypedDict):
    model: str
    max_tokens: int
    tools: list[ToolParam] | None
    temperature: float
    reasoning: Reasoning | None


def _object(value: JsonValue) -> JsonObject:
    return value if isinstance(value, dict) else {}


def _str_or_none(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None


_HIDDEN: Final = "[реплика скрыта: её источники закрыты от LLM или не записаны]"


def _history(
    thread: Sequence[AssistMessageModel],
    before_seq: int,
    limit: int,
    is_open: Callable[[object], bool],
    sources: list[str],
) -> list[MessageParam]:
    """Прошлые реплики; реплика с закрытыми или неизвестными источниками — заглушкой."""
    by_seq = {m.seq: m for m in thread}
    prior = [m for m in thread if m.seq < before_seq and m.kind in _HISTORY_KINDS]
    out: list[MessageParam] = []
    for m in prior[-limit:] if limit > 0 else ():
        body = m.body
        options = m.payload_json.get("options") if isinstance(m.payload_json, dict) else None
        if m.kind == AssistMessageKind.CLARIFY.value and isinstance(options, list) and options:
            body += "\nВарианты: " + "; ".join(map(str, options))
        if (src := lens_context.replayable(m, by_seq, is_open)) is None:
            body = _HIDDEN
        else:
            sources += src
        if m.role == "user":
            out.append({"role": "user", "content": body})
        else:
            out.append({"role": "assistant", "content": body})
    return out


def build_messages(
    *,
    packet: lens_context.PacketResult,
    gaps: Sequence[Gap],
    remarks: Sequence[checks.Remark],
    index: str,
    history: Sequence[MessageParam],
    user_text: str,
    selection: JsonObject | None,
) -> list[MessageParam]:
    """Сообщения после системного; порядок фиксирован (RFC 37 §13.4), стабильное впереди."""
    parts = [lens_context.render(packet)]
    if gaps:
        parts.append("Пробелы:\n" + "\n".join(f"- {g.text}" for g in gaps))
    if remarks:  # порядок §13.4: пакет → пробелы → проверки → индекс evidence
        parts.append(
            "Детерминированные проверки (уже в ленте, не повторяй):\n"
            + "\n".join(
                f"- [{r.severity}] {r.rule}: {r.text}" + (f" ({r.ref})" if r.ref else "")
                for r in remarks
            )
        )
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
            f"- {d['function']['name']}"
            f"({', '.join(read_tools.READ_TOOLS[d['function']['name']].params['properties'])})"
            f" — {d['function']['description']}"
            for d in read_tools.function_defs(allowed.tools)
        )
        parts.append("Тулы чтения:\n" + tools)
    parts.append(protocol.prompt_schema(allowed))
    return "\n\n".join(parts)


def _prompt_remarks(
    s: Session, state: TurnState, deps: LoopDeps, remarks: Sequence[checks.Remark]
) -> list[checks.Remark]:
    """Замечания для модели: о закрытом источнике — нет (лента — человеку), текст под маской."""
    out = []
    for r in remarks:
        named = (r.ref, *r.sources) if r.ref else r.sources
        if any(lens_context.source_closed(s, deps.project_id, x, deps.policy) for x in named):
            state.refused += 1
            continue
        m = llm_privacy.mask(deps.policy, r.text)
        state.masked += m.hits
        out.append(replace(r, text=m.text))
    return out


def _replied_remark(
    s: Session, state: TurnState, deps: LoopDeps, thread: Sequence[AssistMessageModel], seq: object
) -> str:
    """Замечание, на которое ссылается ход (ASI-080): в историю ``remark`` не входит.

    Текст идёт тем же гейтом, что замечания пакета: закрытый ``ref`` или источник —
    только номер, без текста. Замечание без ``sources`` в payload (правила — до ASI-079,
    модели — до ASI-089) построено на неизвестных источниках — тоже только номер.
    """
    m = next((m for m in thread if m.seq == seq and m.kind == "remark"), None)
    if m is None:
        return ""
    p = m.payload_json if isinstance(m.payload_json, dict) else {}
    sources = p.get("sources")
    if not isinstance(sources, list):
        rule = f" (правило {p['rule']})" if p.get("rule") else ""
        return f"\n\nЗамечание №{seq}{rule}: текст не передан, источники неизвестны"
    remark = checks.Remark(
        str(p.get("rule") or "model"), cast("Severity", p.get("severity") or "info"), m.body,
        _str_or_none(p.get("ref")), sources=tuple(map(str, sources)),
    )  # fmt: skip
    shown = _prompt_remarks(s, state, deps, [remark])
    if not shown:
        return f"\n\nЗамечание №{seq}: источник закрыт от LLM, текст не передан"
    state.sources += [r for r in (remark.ref, *remark.sources) if r]
    return f"\n\nЗамечание №{seq}: {shown[0].text}"


def _prepare(s: Session, state: TurnState, deps: LoopDeps) -> int | None:
    """Пакет, промпт и, в режиме check, замечания правил в ленту; вернуть seq последнего."""
    turn, row = _live(s, state)
    thread = store.messages(s, row)
    user = next(m for m in thread if m.turn_id == turn.row_id and m.role == "user")
    payload = user.payload_json if isinstance(user.payload_json, dict) else {}
    selection = _object(payload.get("selection"))
    screen = _object(payload.get("screen"))
    # Без parse: у section якорь предмета остаётся в ref, якорь выделения его не подменит.
    target = TargetRef(
        row.target_kind, row.target_ref, selection=_str_or_none(selection.get("text")),
        anchor=_str_or_none(selection.get("anchor")), screen=_str_or_none(screen.get("name")),
        filters=_str_or_none(screen.get("filters")),
    )  # fmt: skip
    lens, info = resolve_target(s, deps.project_id, target)
    packet = lens.context(
        s, deps.project_id, info, target, row.context_json, deps.policy,
        lens_context.ContextBudget(PACKET_TOKENS), utterance=user.body,
    )  # fmt: skip
    remarks = (
        checks.run_checks(s, deps.project_id, lens, info) if state.mode is AssistMode.CHECK else ()
    )
    state.registry = citations.EvidenceRegistry.from_payloads(
        m.payload_json
        for m in thread
        if m.kind == AssistMessageKind.EVIDENCE.value and isinstance(m.payload_json, list)
    )
    mark = state.registry.mark()
    ids = []
    for item in packet.items:
        ref = item.ref or ""  # в пакете ref есть всегда: None бывает лишь у чипа до хода
        kind = ref.partition(":")[0]
        ids.append(state.registry.register(kind, ref, item.revision, item.tokens).id)
        state.read.append(read_tools.SourceRef(kind, ref, item.revision))
        state.sources += item.sources if item.sources is not None else (ref,)
    is_open = lens_context.replay_gate(s, deps.project_id, deps.policy)
    # Текущая реплика — вариант уточнения, которое с тех пор закрыто: вариант писала модель.
    user_src = lens_context.replayable(user, {m.seq: m for m in thread}, is_open)
    user_text = user.body if user_src is not None else _HIDDEN
    state.sources += user_src or ()
    state.masked += packet.masked
    state.refused += sum(1 for _, why in packet.refused if why != "not-found")
    state.tools = lens.read_tools
    state.target = info
    state.ops = ops_for(lens, info, policy.allowed_ops(lens, state.mode, state.requester_role))
    state.system = prompts.system_prompt(mode=state.mode, lens_prompt=lens.prompt)
    if state.mode is AssistMode.GENERATE:
        ops = _OPS + "\n".join(map(proposals.op_line, state.ops))
        state.system += "\n\n" + (ops if state.ops else _NO_PROPOSE)
    state.messages = build_messages(
        packet=packet,
        gaps=lens.gaps(s, deps.project_id, info),
        remarks=_prompt_remarks(s, state, deps, remarks),
        index=state.registry.index_text(
            lambda ref: ref.partition(":")[0] in _NAMED_KINDS and not is_open([ref])
        ),
        history=_history(thread, user.seq, deps.cfg.assist.history_turns, is_open, state.sources),
        user_text=user_text + _replied_remark(s, state, deps, thread, payload.get("reply_to")),
        selection=selection,
    )
    now = deps.now()
    _evidence(s, row, turn, state, mark, now)
    # До первого вызова LLM и в этой транзакции: замечания остаются при любом исходе хода.
    for r in remarks:
        store.append_message(
            s, row, turn=turn, role="tool", kind="remark", author=ASSIST_AUTHOR, body=r.text,
            payload={"severity": r.severity, "ref": r.ref, "cites": list(r.cites or ids[:1]),
                     "rule": r.rule, "sources": list(r.sources)},
            now=now,
        )  # fmt: skip
    state.remarks = len(remarks)
    return store.messages(s, row)[-1].seq if remarks else None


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
    if turn.cancel_requested:  # отмена пришла во время вызова LLM: его результат отброшен
        raise _Stop(_CANCELLED)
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
        payload: JsonObject = {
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
        state.sources += res.sources
    state.steps += 1
    _evidence(s, row, turn, state, mark, now)
    _counters(turn, state, now)
    return texts, store.messages(s, row)[-1].seq


def _feedback(message: ChatMessage, texts: Sequence[str], fill: str) -> list[MessageParam]:
    """Ответ модели и реакция на него: ``role=tool`` на каждый вызов либо одно ``user``."""
    calls = message.tool_calls or []
    if calls:
        results = [(c.id, texts[i] if i < len(texts) else fill) for i, c in enumerate(calls)]
        return protocol.tool_result_messages(message, results)
    return [
        {"role": "assistant", "content": message.content or ""},
        {"role": "user", "content": "\n\n".join(texts) or fill},
    ]


# --- предложения -------------------------------------------------------------------------


def _propose(
    s: Session, state: TurnState, deps: LoopDeps, action: protocol.Propose, *, final: bool
) -> tuple[proposals.ProposalOutcome, ...]:
    """Записать предложения действия; отказ при неизрасходованной починке откатывает шаг целиком."""
    turn, row = _live(s, state)
    if turn.cancel_requested:  # отмена пришла во время вызова LLM: его результат отброшен
        raise _Stop(_CANCELLED)
    assert state.target is not None  # выставлен в _prepare
    # Фоновый ход исполняется позже turn_start: уровень проекта (с потолком узла) мог упасть.
    # Смена роли вызывающего за время хода не проверяется: в фоне привязки запроса нет.
    level = policy.policy_get(s, deps.project_id, cfg=deps.cfg).effective_level
    if level is not AssistAccessLevel.DRAFT:
        name = level.value if level is not None else AssistAccessLevel.READ.value
        store.append_message(
            s, row, turn=turn, role="agent", kind="error", author=ASSIST_AUTHOR,
            body=f"Предложения не созданы: уровень ассистента в проекте теперь {name}.",
            payload={"code": "access_level", "level": name, "retryable": False}, now=deps.now(),
        )  # fmt: skip
        return ()
    drafts = [
        proposals.ProposalDraft(
            p.op,
            dict(p.args),
            p.rationale,
            citations.validate_ids(state.registry, p.basis),
            {
                name: citations.validate_blocks(state.registry, [b.model_dump() for b in blocks])
                for name, blocks in (p.body_blocks or {}).items()
            },
        )
        for p in action.proposals
    ]
    out = proposals.propose(
        s, deps.project_id, row=row, turn=turn, target=state.target, allowed_ops=state.ops,
        drafts=drafts, cfg=deps.cfg.assist, now=deps.now(), sources=_sources(state),
        policy=deps.policy,
    )  # fmt: skip
    rejected = [f"{o.op}: {o.detail}" for o in out if o.outcome == "rejected"]
    if rejected and not final:
        raise protocol.ActionParseError("proposal", _REJECTED.format("; ".join(rejected)))
    return tuple(out)


# --- вызов модели ------------------------------------------------------------------------


async def _call(
    state: TurnState, deps: LoopDeps, tier: _Tier, allowed: protocol.Allowed
) -> tuple[protocol.AnyAction, ChatMessage] | None:
    """Вызов яруса; одна починка на ярус, вторая неудача — ``None``."""
    transport = state.transport[tier.name]
    base = len(state.messages)
    ceiling, widened = tier.max_tokens, False
    while True:
        end, left = await _tx(deps, functools.partial(_checkpoint, state=state, deps=deps))
        if end is not None:
            raise _Stop(end)
        use_tools = transport.protocol == "tools"
        # один ответ не выводит ход за лимит больше чем на размер промпта
        sent = min(ceiling, left)
        messages: list[MessageParam] = [
            {"role": "system", "content": _system(state, allowed, transport.protocol)},
            *state.messages,
        ]
        call: _CallParams = {
            "model": tier.model,
            "max_tokens": sent,
            "tools": protocol.function_defs(allowed) if use_tools else None,
            "temperature": TEMPERATURE,
            "reasoning": tier.reasoning,
        }
        # ASI-082: потоком — только финальный ярус и первая попытка; починка — обычным вызовом.
        streamed = tier.name == "main" and tier.failures == 0 and streams(deps)
        try:
            reply = await (
                _stream(state, deps, transport.protocol, messages, call)
                if streamed
                else gateway_chat(deps.adapter, deps.gateway, messages, **call)
            )
        except llm_gateway.LLMCallError as exc:
            await _settle(state, deps)
            # Рассуждения съели потолок: один повтор с удвоенным, если остаток хода позволяет.
            cut = exc.code == "empty" and exc.finish_reason == "length"
            if cut and not widened and _turn_left(state, deps) > sent:
                ceiling, widened = 2 * sent, True
                continue
            raise
        finally:
            await _settle(state, deps)  # и при ошибке `empty`: вызов оплачен
        state.masked += reply.masked
        state.masked_guard += reply.masked
        try:
            out = (
                protocol.parse_tool_reply(reply.message, allowed)
                if use_tools
                else protocol.parse_json_reply(reply.message.content or "", allowed)
            )
            if isinstance(out.action, protocol.Propose):
                state.proposed = await _tx(
                    deps,
                    functools.partial(
                        _propose, state=state, deps=deps, action=out.action,
                        final=tier.failures > 0,
                    ),
                )  # fmt: skip
        except protocol.ActionParseError as err:
            if streamed:  # показанные блоки итог не примет
                streaming.publish((deps.project_id, state.turn_id), protocol.RESET)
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


def streams(deps: LoopDeps) -> bool:
    return deps.cfg.assist.stream and supports_streaming(deps.adapter)


def _cancel_requested(s: Session, state: TurnState) -> bool:
    return bool(_live(s, state)[0].cancel_requested)


def _cited(state: TurnState, event: protocol.StreamEvent) -> protocol.StreamEvent:
    """Цитаты блока — той же проверкой, что у итога: поток не показывает больше, чем запись."""
    if event.kind != "block":
        return event
    (block,) = citations.validate_blocks(
        state.registry, [{"text": event.text, "cites": list(event.cites)}]
    )
    return replace(event, cites=block.cites, confirmed=block.confirmed)


async def _stream(
    state: TurnState,
    deps: LoopDeps,
    transport: protocol.Transport,
    messages: list[MessageParam],
    call: _CallParams,
) -> llm_gateway.LLMReply:
    """Вызов потоком: проверенные блоки — в концентратор хода, итог — как у ``chat``."""
    key = (deps.project_id, state.turn_id)
    parser = protocol.BlockStreamParser(transport)
    checked: float | None = None

    async def on_chunk(chunk: ChatChunk) -> None:
        nonlocal checked
        now = time.monotonic()
        if checked is None or now - checked >= CANCEL_CHECK_S:  # флаг — короткой транзакцией
            checked = now
            if await _tx(deps, functools.partial(_cancel_requested, state=state)):
                raise _Stop(_CANCELLED)  # шлюз учтёт полученное оценкой
        for event in parser.feed_chunk(chunk):
            streaming.publish(key, _cited(state, event))

    return await llm_gateway.stream(deps.adapter, deps.gateway, messages, on_chunk=on_chunk, **call)


async def _drive(state: TurnState, deps: LoopDeps) -> _End:
    seq = await _tx(deps, functools.partial(_prepare, state=state, deps=deps))
    if seq is not None:
        await event_bus.publish(
            state.project_slug,
            "assist.step",
            {
                "session_id": state.session_id,
                "turn_no": state.turn_no,
                "seq": seq,
                "tool": "checks",
                "summary": f"проверки: {state.remarks}",
            },
        )
    cfg = deps.cfg
    tools, ops = frozenset(state.tools), frozenset(state.ops)

    def allowed(*actions: str) -> protocol.Allowed:
        return protocol.Allowed(frozenset(actions), tools, ops, state.mode)

    last = ("propose", "answer") if ops else ("answer",)

    # "off": шлюз сам опустит до "minimal" там, где рассуждения обязательны
    main = _Tier(
        "main",
        state.model,
        min(cfg.max_tokens, cfg.assist.main_max_tokens),
        cfg.assist.main_reasoning,
    )
    single = state.lite_model == state.model  # lite не задан: ярус чтения сам отвечает
    lite = (
        replace(main, name="lite")
        if single
        else _Tier(
            "lite",
            state.lite_model,
            min(cfg.max_tokens, cfg.assist.lite_max_tokens),
            cfg.assist.lite_reasoning,
        )
    )
    reading = allowed("read", "ask", *last) if single else allowed("read", "ask", "ready")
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
    got = await _call(state, deps, main, allowed(*last) if capped else allowed("ask", *last))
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
    if isinstance(action, protocol.Propose):  # предложения уже записаны шагом (_propose)
        return _End(stopped, protocol.Answer(action="answer", blocks=action.answer))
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

    def say(kind: str, body: str, payload: JsonObject) -> None:
        store.append_message(
            s, row, turn=turn, role="agent", kind=kind, author=ASSIST_AUTHOR, body=body,
            payload=payload, now=now,
        )  # fmt: skip

    action = end.action
    sources = _sources(state)
    if isinstance(action, protocol.Ask):
        say(
            "clarify", action.ask,
            {"ask": action.ask, "why": action.why, "options": list(action.options), "sources": list(sources)},
        )  # fmt: skip
        return 0, 0
    if action is None:
        say("error", end.detail or "Ход завершён с ошибкой.", {"code": end.code, **end.extra, "retryable": end.retryable})  # fmt: skip
        return 0, 0
    blocks = citations.validate_blocks(state.registry, [b.model_dump() for b in action.blocks])
    say(
        "text",
        citations.render_blocks(blocks),
        {
            "blocks": [{"text": b.text, "cites": list(b.cites), "confirmed": b.confirmed} for b in blocks],
            "assumptions": list(action.assumptions),
            "sources": list(sources),
        },
    )  # fmt: skip
    for r in action.remarks:  # protocol.check оставляет их только в режиме check
        cites = list(citations.validate_ids(state.registry, r.cites))
        payload: JsonObject = {
            "severity": r.severity, "ref": r.ref, "cites": list(cites), "confirmed": bool(cites),
            "sources": list(sources),
        }  # fmt: skip
        say("remark", r.text, payload)
    return len(action.remarks), sum(1 for b in blocks if not b.confirmed)


def _sources(state: TurnState) -> list[str]:
    return list(dict.fromkeys(state.sources))


def _finish(s: Session, state: TurnState, deps: LoopDeps, end: _End) -> tuple[int, AssistStopped]:
    turn, row = _live(s, state)
    if turn.cancel_requested and end.action is not None:
        end = _CANCELLED  # отмена пришла во время последнего вызова: его ответ отброшен
    now = deps.now()
    remarks, unconfirmed = _write_result(s, row, turn, state, end, now)
    remarks += state.remarks  # §15.5: всего замечаний хода, с детерминированными
    unconfirmed += sum(len(o.dropped_blocks) for o in state.proposed)  # и не вошедшие в тело
    _counters(turn, state, now)
    turn.status = AssistTurnStatus.DONE
    turn.stopped = end.stopped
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
    audit.emit_turn(
        s,
        row,
        turn,
        project_slug=state.project_slug,
        read=[{"ref": ref, "revision": rev} for ref, rev in list(read)[:MAX_READ_IN_EVENT]],
        proposals=list(dict.fromkeys(o.approval_id for o in state.proposed if o.approval_id)),
        remarks=remarks,
        unconfirmed=unconfirmed,
        masked=state.masked,
        masked_guard=state.masked_guard,
        refused=state.refused,
    )
    s.flush()
    return store.messages(s, row)[-1].seq, end.stopped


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
        seq, stopped = await _tx(deps, functools.partial(_finish, state=state, deps=deps, end=end))
    except _Aborted:
        return Outcome(None, aborted=True)
    await event_bus.publish(
        state.project_slug, "assist.turn_done", {**head, "seq": seq, "stopped": stopped.value}
    )
    return Outcome(stopped)
