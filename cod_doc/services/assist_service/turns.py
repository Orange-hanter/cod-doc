"""Ход ассистента: постановка и исполнение (RFC 37 §13.1–§13.3, §22).

``turn_start`` синхронен, не зовёт LLM и не коммитит: поверхность коммитит транзакцию
и только потом запускает исполнение. Все отказы происходят до создания хода.
``turn_run`` забирает ход условным UPDATE и отдаёт его циклу (``loop.run``); транзакций
вокруг вызовов LLM не держит. ``turn`` — обе половины подряд, для CLI и MCP.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from cod_doc.agent.adapters.base import supports_streaming
from cod_doc.domain.entities import (
    ASSIST_AUTHOR,
    AssistMessageKind,
    AssistMode,
    AssistSessionStatus,
    AssistStopped,
    AssistTurnStatus,
)
from cod_doc.infra.db import (
    assert_schema_head,
    db_for_entry,
    db_url_for_entry,
    sqlite_file_path,
    transactional,
)
from cod_doc.infra.models import AssistSessionModel, AssistTurnModel, ProjectModel
from cod_doc.services import (
    llm_gateway,
    llm_privacy,
    llm_spend,
    model_catalog,
    question_service,
    request_identity,
)
from cod_doc.services.project_lookup import find_project_id

from . import audit, background, lens_context, loop, policy, protocol, store, streaming
from .errors import (
    AssistBudgetError,
    AssistLLMUnavailableError,
    AssistPrivacyError,
    AssistSessionClosedError,
    AssistTargetError,
)
from .lenses import TargetRef, resolve_target
from .privacy import policy_for

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.agent.adapters.base import LLMAdapter
    from cod_doc.config import Config
    from cod_doc.domain.entities import AssistMessage
    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonObject

    from .lenses import TargetInfo

__all__ = [
    "MAX_USER_TEXT",
    "TurnResult",
    "TurnTicket",
    "cancel",
    "recover_interrupted",
    "turn",
    "turn_run",
    "turn_start",
]

MAX_USER_TEXT: Final = 8000
TITLE_CHARS: Final = 120
QUEUED_GRACE_S: Final = 5
#: Период тикера heartbeat; порог ``heartbeat_stale_s`` (120 с) — четыре периода.
HEARTBEAT_EVERY_S: float = 30.0
logger = logging.getLogger(__name__)
#: Реплики, на которые отвечают выбором.
_REPLYABLE: Final = (AssistMessageKind.CLARIFY.value,)
#: Реплики, на которые ссылается обычный ход: «Сгенерировать правку» по замечанию (ASI-080),
#: «Перегенерировать» предложение (ASI-055). Реплика хода остаётся ``text``.
_REFERABLE: Final = (AssistMessageKind.REMARK.value, AssistMessageKind.PROPOSAL.value)
_WEAK_ROLES: Final = (request_identity.ROLE_READER, request_identity.ROLE_RESPONDER)


@dataclass(frozen=True, slots=True)
class TurnTicket:
    session_id: str
    turn_id: int
    turn_no: int
    user_seq: int
    created_session: bool


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)  # SQLite — наивное


def _finish(
    session: Session,
    s: AssistSessionModel,
    turn: AssistTurnModel,
    now: datetime,
    stopped: AssistStopped,
    body: str,
    *,
    retryable: bool,
) -> None:
    """Закрыть ход без исполнителя: ``done/<stopped>``, реплика ``error`` и событие ``assist.turn``."""
    turn.status = AssistTurnStatus.DONE
    turn.stopped = stopped
    turn.finished_at = now
    store.append_message(
        session, s, turn=turn, role="agent", kind="error", author=ASSIST_AUTHOR, body=body,
        payload={"code": stopped.value, "retryable": retryable}, now=now,
    )  # fmt: skip
    slug = session.scalars(
        select(ProjectModel.slug).where(ProjectModel.row_id == s.project_id)
    ).one()
    audit.emit_turn(session, s, turn, project_slug=slug)  # иначе у хода нет записи аудита


def _interrupt(
    session: Session, s: AssistSessionModel, turn: AssistTurnModel, now: datetime
) -> None:
    _finish(
        session, s, turn, now, AssistStopped.INTERRUPTED,
        "Ход прерван: исполнитель перестал отвечать.", retryable=True,
    )  # fmt: skip


def _stale(turn: AssistTurnModel, cfg: Config, now: datetime) -> bool:
    seen = turn.heartbeat_at or turn.started_at or turn.created_at
    return _aware(seen) < now - timedelta(seconds=cfg.assist.heartbeat_stale_s)


def recover_interrupted(
    session: Session,
    *,
    cfg: Config,
    project_id: ProjectId | None = None,
    now: datetime | None = None,
) -> int:
    """Закрыть ходы ``queued``/``running`` без heartbeat дольше порога; вернуть их число.

    Порог общий для всех процессов одной БД: ход демона MCP восстановит веб и наоборот.
    Исполнитель, проигравший гонку, увидит ``done`` перед следующей записью и остановится.
    """
    now = now or datetime.now(UTC)
    query = (
        select(AssistTurnModel, AssistSessionModel)
        .join(AssistSessionModel, AssistSessionModel.row_id == AssistTurnModel.session_id)
        .where(
            AssistTurnModel.status.in_(
                [AssistTurnStatus.QUEUED.value, AssistTurnStatus.RUNNING.value]
            )
        )
    )
    if project_id is not None:  # БД hub-режима общая на проекты
        query = query.where(AssistSessionModel.project_id == project_id)
    stale = [(t, s) for t, s in session.execute(query) if _stale(t, cfg, now)]
    for turn, row in stale:
        _interrupt(session, row, turn, now)
    session.flush()
    return len(stale)


def recover_registered(cfg: Config) -> int:
    """``recover_interrupted`` во всех проектах реестра — старт веба и демона MCP.

    Проект без файла БД или с отставшей схемой пропускается: ``db_for_entry`` создал бы
    ``.cod-doc/state.db`` (ASI-088). Сбой одного проекта — запись в лог, не отказ старта.
    """
    total = 0
    for entry in cfg.list_projects():
        try:
            path = sqlite_file_path(db_url_for_entry(entry))
            if path is not None and not path.exists():
                continue
            factory, engine = db_for_entry(entry)
            assert_schema_head(engine, entry.name)
            with transactional(factory) as session:
                pid = find_project_id(session, entry.name)
                if pid is not None:
                    total += recover_interrupted(session, cfg=cfg, project_id=pid)
        except Exception:
            logger.exception("Проект %s: восстановление ходов ассистента не удалось", entry.name)
    return total


def _limits(
    session: Session, project_id: ProjectId, cfg: Config, requester_role: str
) -> policy.Limits:
    return policy.effective_limits(
        policy.policy_get(session, project_id, cfg=cfg),
        cfg,
        weak_role=requester_role in _WEAK_ROLES,
    )


def budget_left(
    session: Session, project_id: ProjectId, *, caller: policy.Caller, cfg: Config,
    now: datetime | None = None,
) -> llm_spend.BudgetLeft:  # fmt: skip
    """Суточный остаток ``caller`` в корзине ``assist`` — ровно то, что проверит ход (§15.3)."""
    limits = _limits(session, project_id, cfg, caller.role or "local")
    return llm_spend.check(
        session, project_id, bucket="assist", actor=caller.spend_actor,
        project_day=limits.tokens_per_day, member_day=limits.tokens_per_member_day, now=now,
    )  # fmt: skip


def _reply_kind(
    session: Session, s: AssistSessionModel, reply_to: int, option: int | None
) -> tuple[str, str | None]:
    """Проверить ``reply_to``/``option``; вернуть (текст варианта или None)."""
    thread = store.messages(session, s)
    target = next((m for m in thread if m.seq == reply_to), None)
    if target is not None and target.kind in _REFERABLE:
        if option is not None:
            raise ValueError(f"option={option}: у реплики {reply_to} нет вариантов")
        return AssistMessageKind.TEXT.value, None
    if target is None or target.kind not in _REPLYABLE:
        raise ValueError(f"reply_to={reply_to}: нет реплики clarify, remark или proposal")
    if any(
        m.kind == AssistMessageKind.REPLY.value
        and isinstance(m.payload_json, dict)
        and m.payload_json.get("reply_to") == reply_to
        for m in thread
    ):
        raise ValueError(f"reply_to={reply_to}: на реплику уже ответили")
    if option is None:
        return AssistMessageKind.REPLY.value, None
    options = target.payload_json.get("options") if isinstance(target.payload_json, dict) else None
    if not isinstance(options, list) or not 0 <= option < len(options):
        raise ValueError(f"option={option}: вне диапазона вариантов реплики {reply_to}")
    return AssistMessageKind.REPLY.value, str(options[option])


def _target_of(
    session: Session, project_id: ProjectId, session_id: str | None, target: TargetRef | None
) -> TargetRef:
    if (session_id is None) == (target is None):
        raise ValueError("нужен ровно один из session_id и target")
    if target is not None:
        return target
    assert session_id is not None
    row = store.session_by_id(session, project_id, session_id)
    if row is None:
        raise AssistTargetError("session", session_id)
    if row.status != AssistSessionStatus.OPEN.value:
        raise AssistSessionClosedError(session_id)
    return TargetRef.parse(f"{row.target_kind}:{row.target_ref}")


def check_ref(session: Session, project_id: ProjectId, ref: str, cfg: Config) -> None:
    """``AssistPrivacyError``, если источник ``kind:key`` закрыт от LLM (llm-ignore, restricted)."""
    pol = policy_for(session, project_id, cfg)
    kind, _, key = ref.partition(":")
    if kind in ("document", "section"):
        closed = lens_context.doc_refusal(session, project_id, key.split("#", 1)[0], pol)
        if closed is not None and closed != "not-found":  # любая другая причина — отказ
            raise AssistPrivacyError(ref, closed)
    elif llm_privacy.is_ignored(pol, ref):
        raise AssistPrivacyError(ref, "llm-ignore")


def check_privacy(session: Session, project_id: ProjectId, info: TargetInfo, cfg: Config) -> None:
    for ref in lens_context.gate_refs(info):
        check_ref(session, project_id, ref, cfg)


def question_owner(
    session: Session, project_id: ProjectId, lens_name: str, info: TargetInfo
) -> str | None:
    if lens_name != "question":
        return None
    q = question_service.get(session, project_id, info.ref)
    return q.owner if q is not None else None


def turn_start(
    session: Session,
    project_id: ProjectId,
    *,
    text: str,
    mode: AssistMode,
    caller: policy.Caller,
    session_id: str | None = None,
    target: TargetRef | None = None,
    reply_to: int | None = None,
    option: int | None = None,
    cfg: Config,
    now: datetime | None = None,
) -> TurnTicket:
    now = now or datetime.now(UTC)
    clean = text.strip()
    if len(clean) > MAX_USER_TEXT:
        raise ValueError(f"text: длиннее {MAX_USER_TEXT} символов")
    if not clean and (reply_to is None or option is None):
        raise ValueError("text: пустая реплика")
    ref = _target_of(session, project_id, session_id, target)
    lens, info = resolve_target(session, project_id, ref)
    owner = question_owner(session, project_id, lens.name, info)
    allowed = policy.authorize(
        session, project_id, caller=caller, action="turn", lens=lens, mode=mode,
        question_owner=owner, cfg=cfg,
    )  # fmt: skip
    if not llm_gateway.is_available(cfg):
        raise AssistLLMUnavailableError("LLM не настроен: задайте API-ключ в /settings")
    check_privacy(session, project_id, info, cfg)
    left = budget_left(session, project_id, caller=caller, cfg=cfg, now=now)
    if (scope := left.scope_below(cfg.assist.budget.reserve)) is not None:
        raise AssistBudgetError(scope, left.resets_at)
    row, created = store.get_or_create_open_session(
        session, project_id, kind=info.kind, ref=info.ref, uid=info.uid, lens=lens.name,
        author=caller.author, title=clean[:TITLE_CHARS],
        context=[{"ref": info.graph_ref, "source": "target", "by": ASSIST_AUTHOR, "excluded": False}],
        now=now,
    )  # fmt: skip
    kind, option_text = AssistMessageKind.TEXT.value, None
    if reply_to is not None:
        kind, option_text = _reply_kind(session, row, reply_to, option)
    clean = clean or (option_text or "")
    if created:
        audit.emit_opened(
            session, row, invoked_by=caller.author, role=allowed.requester_role,
            project_slug=store.project_slug(session, project_id),
        )  # fmt: skip
    elif not store.messages(session, row, kinds=[AssistMessageKind.TEXT.value]):
        row.title = clean[
            :TITLE_CHARS
        ]  # сессия открыта без реплик (sessions.open): заголовок — первая

    active = store.active_turn(session, row)
    if active is not None and _stale(active, cfg, now):
        _interrupt(session, row, active, now)
    last = session.scalars(
        select(AssistTurnModel)
        .where(AssistTurnModel.session_id == row.row_id)
        .order_by(AssistTurnModel.turn_no.desc())
    ).first()
    forced_json = last is not None and last.protocol == "json"
    protocol = (
        "tools" if model_catalog.supports_tool_calls(cfg.model) and not forced_json else "json"
    )
    turn = store.create_turn(
        session, row, mode=mode.value, requested_by=caller.author, spend_actor=caller.spend_actor,
        requester_role=allowed.requester_role, protocol=protocol, model=cfg.model,
        lite_model=llm_gateway.lite_model(cfg), now=now,
    )  # fmt: skip
    chips = [c["ref"] for c in row.context_json if not c.get("excluded") and c.get("ref")]
    payload: JsonObject = {"mode": mode.value}
    if ref.selection:
        payload["selection"] = {"text": ref.selection, "anchor": ref.anchor}
    if ref.screen or ref.filters:  # линза project: экран вопроса доходит до промпта (ASI-076)
        payload["screen"] = {"name": ref.screen, "filters": ref.filters}
    if reply_to is not None:
        payload |= {"reply_to": reply_to, "option": option}
    payload["context"] = list(chips)
    msg = store.append_message(
        session, row, turn=turn, role="user", kind=kind, author=caller.author, body=clean,
        payload=payload, now=now,
    )  # fmt: skip
    return TurnTicket(row.session_id, turn.row_id, turn.turn_no, msg.seq, created)


def cancel(
    session: Session,
    project_id: ProjectId,
    session_id: str,
    turn_no: int,
    *,
    caller: policy.Caller,
    cfg: Config,
    now: datetime | None = None,
) -> bool:
    """Поднять ``cancel_requested``; ``False`` — ход уже завершён.

    Идущий вызов LLM не прерывается: исполнитель читает флаг перед вызовом и после него,
    отмена ждёт ответа или таймаута (до ``call_timeout_s``). Принудительная отмена задачи
    оставила бы расход вызова незаписанным.
    """
    now = now or datetime.now(UTC)
    row = store.session_by_id(session, project_id, session_id)
    turn = (
        session.scalars(
            select(AssistTurnModel).where(
                AssistTurnModel.session_id == row.row_id, AssistTurnModel.turn_no == turn_no
            )
        ).first()
        if row is not None
        else None
    )
    if row is None or turn is None:
        raise AssistTargetError("turn", f"{session_id}/{turn_no}")
    policy.authorize(
        session, project_id, caller=caller, action="cancel", turn_requested_by=turn.requested_by,
        cfg=cfg,
    )  # fmt: skip
    if turn.status == AssistTurnStatus.DONE.value:
        return False
    turn.cancel_requested = True
    ownerless = turn.status == AssistTurnStatus.QUEUED.value and turn.started_at is None
    if ownerless and _aware(turn.created_at) < now - timedelta(seconds=QUEUED_GRACE_S):
        # Исполнителя нет — флаг никто не прочтёт: закрыть сразу.
        turn.status = AssistTurnStatus.DONE
        turn.stopped = AssistStopped.CANCELLED
        turn.finished_at = now
        store.append_message(
            session, row, turn=turn, role="agent", kind="error", author=ASSIST_AUTHOR,
            body="Ход отменён.", payload={"code": "cancelled", "retryable": False}, now=now,
        )  # fmt: skip
    session.flush()
    return True


def abort(
    session: Session,
    project_id: ProjectId,
    session_id: str,
    turn_no: int,
    *,
    caller: policy.Caller,
    cfg: Config,
    now: datetime | None = None,
) -> bool:
    """Закрыть ход ``done/cancelled`` сразу, когда исполнитель заведомо мёртв (Ctrl+C в CLI).

    В отличие от ``cancel`` не ждёт флага: иначе ход висит ``running`` до
    ``recover_interrupted`` и блокирует новые ходы сессии. ``False`` — ход уже завершён.
    """
    now = now or datetime.now(UTC)
    if not cancel(session, project_id, session_id, turn_no, caller=caller, cfg=cfg, now=now):
        return False
    row = store.session_by_id(session, project_id, session_id)
    if row is not None:
        turn = session.scalars(
            select(AssistTurnModel).where(
                AssistTurnModel.session_id == row.row_id, AssistTurnModel.turn_no == turn_no
            )
        ).one()
        if turn.status != AssistTurnStatus.DONE.value:  # cancel мог закрыть ход без исполнителя
            _finish(
                session, row, turn, now, AssistStopped.CANCELLED, "Ход отменён.", retryable=False
            )
            session.flush()
    return True


# --- исполнение (ASI-023) ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class TurnResult:
    session_id: str
    turn_no: int
    mode: AssistMode
    stopped: AssistStopped | None  # None — ход ещё исполняет другой вызов turn_run
    messages: tuple[AssistMessage, ...]  # реплики этого хода, включая реплику пользователя
    proposals: tuple[str, ...]  # approval_id предложений этого хода
    tokens_in: int
    tokens_out: int
    budget_left: llm_spend.BudgetLeft


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _owned(
    session: Session, project_id: ProjectId, turn_id: int
) -> tuple[AssistTurnModel, AssistSessionModel]:
    turn = session.get(AssistTurnModel, turn_id)
    row = session.get(AssistSessionModel, turn.session_id) if turn is not None else None
    if turn is None or row is None or row.project_id != project_id:
        raise AssistTargetError("turn", str(turn_id))
    return turn, row


def _claim(
    session: Session,
    session_factory: sessionmaker[Session],
    project_id: ProjectId,
    turn_id: int,
    adapter: LLMAdapter,
    cfg: Config,
    now: Callable[[], datetime],
) -> tuple[loop.TurnState, loop.LoopDeps] | None:
    """``queued → running`` условным UPDATE; ``None`` — ход уже исполняется или завершён."""
    turn, row = _owned(session, project_id, turn_id)
    moment = now()
    claimed = session.execute(
        update(AssistTurnModel)
        .where(
            AssistTurnModel.row_id == turn_id,
            AssistTurnModel.status == AssistTurnStatus.QUEUED.value,
        )
        .values(status=AssistTurnStatus.RUNNING, started_at=moment, heartbeat_at=moment)
        .execution_options(synchronize_session=False)
    )
    if not getattr(claimed, "rowcount", 0):
        return None
    slug = session.scalars(select(ProjectModel.slug).where(ProjectModel.row_id == project_id)).one()
    model = turn.model or cfg.model
    lite = turn.lite_model or llm_gateway.lite_model(cfg)
    forced: protocol.Transport | None = "json" if turn.protocol == "json" else None
    main_transport = protocol.TransportState(
        protocol.select_transport(model, adapter, forced=forced)
    )
    lite_transport = (
        main_transport
        if lite == model
        else protocol.TransportState(protocol.select_transport(lite, adapter, forced=forced))
    )
    state = loop.TurnState(
        turn_id=turn_id,
        session_id=row.session_id,
        turn_no=turn.turn_no,
        project_slug=slug,
        mode=AssistMode(turn.mode),
        requested_by=turn.requested_by,
        spend_actor=turn.spend_actor,
        requester_role=turn.requester_role,
        model=model,
        lite_model=lite,
        transport={"lite": lite_transport, "main": main_transport},
    )
    privacy = policy_for(session, project_id, cfg)
    # Шлюз зовёт spend синхронно в цикле событий: там только буфер, запись делает цикл хода.
    gateway = llm_gateway.GatewayContext(
        privacy, spend=state.spent.append, timeout_s=cfg.assist.call_timeout_s
    )
    return state, loop.LoopDeps(
        session_factory, project_id, adapter, cfg, privacy, gateway, now,
        limits=_limits(session, project_id, cfg, turn.requester_role),
        record_spend=llm_spend.recorder(
            session_factory, project_id, bucket="assist", actor=turn.spend_actor
        ),
    )  # fmt: skip


def _result(
    session: Session, project_id: ProjectId, turn_id: int, cfg: Config, now: datetime
) -> TurnResult:
    turn, row = _owned(session, project_id, turn_id)
    limits = _limits(session, project_id, cfg, turn.requester_role)
    left = llm_spend.check(
        session, project_id, bucket="assist", actor=turn.spend_actor,
        project_day=limits.tokens_per_day, member_day=limits.tokens_per_member_day, now=now,
    )  # fmt: skip
    thread = [m for m in store.messages(session, row) if m.turn_id == turn.row_id]
    return TurnResult(
        session_id=row.session_id,
        turn_no=turn.turn_no,
        mode=AssistMode(turn.mode),
        stopped=AssistStopped(turn.stopped) if turn.stopped else None,
        messages=tuple(store.to_message(m) for m in thread),
        proposals=tuple(
            dict.fromkeys(
                str(m.payload_json["approval_id"])
                for m in thread
                if m.kind == AssistMessageKind.PROPOSAL.value and isinstance(m.payload_json, dict)
            )
        ),
        tokens_in=turn.tokens_in,
        tokens_out=turn.tokens_out,
        budget_left=left,
    )


async def _heartbeat(
    session_factory: sessionmaker[Session],
    turn_id: int,
    every_s: float,
    now: Callable[[], datetime],
) -> None:
    """Тикер живого хода: один вызов LLM с повторами адаптера длиннее ``heartbeat_stale_s``."""

    def beat() -> None:
        with transactional(session_factory) as s:
            s.execute(
                update(AssistTurnModel)
                .where(
                    AssistTurnModel.row_id == turn_id,
                    AssistTurnModel.status == AssistTurnStatus.RUNNING.value,
                )
                .values(heartbeat_at=now())
                .execution_options(synchronize_session=False)
            )

    while True:
        await asyncio.sleep(every_s)
        try:
            await asyncio.to_thread(beat)
        except OperationalError:  # database is locked: до порога ещё три периода
            logger.warning("heartbeat хода %s пропущен", turn_id, exc_info=True)
        except Exception:
            # Любой другой сбой тоже не должен молча остановить тикер: живой ход тогда
            # дожил бы до порога без heartbeat и был бы признан прерванным.
            logger.exception("heartbeat хода %s: сбой, тикер продолжает", turn_id)


async def turn_run(
    session_factory: sessionmaker[Session],
    project_id: ProjectId,
    turn_id: int,
    *,
    adapter: LLMAdapter,
    cfg: Config,
    now: Callable[[], datetime] = _utcnow,
) -> TurnResult:
    """Исполнить поставленный ход; повторный вызов для того же хода отдаёт его итог без работы."""

    def claim() -> tuple[loop.TurnState, loop.LoopDeps] | None:
        with transactional(session_factory) as s:
            return _claim(s, session_factory, project_id, turn_id, adapter, cfg, now)

    def result() -> TurnResult:
        with transactional(session_factory) as s:
            return _result(s, project_id, turn_id, cfg, now())

    key = (project_id, turn_id)
    # ASI-082: концентратор — до claim, чтобы SSE клиента не застал ход без него; закрыт —
    # после записи итога, когда лента уже отдаёт итоговую реплику.
    if cfg.assist.stream and supports_streaming(adapter):
        streaming.open(key)
    try:
        claimed = await asyncio.to_thread(claim)
        if claimed is not None:
            ticker = asyncio.create_task(
                _heartbeat(session_factory, turn_id, HEARTBEAT_EVERY_S, now)
            )
            try:
                await loop.run(*claimed)
            finally:
                ticker.cancel()
    finally:
        streaming.close(key)
    return await asyncio.to_thread(result)


async def turn(
    session_factory: sessionmaker[Session],
    project_id: ProjectId,
    *,
    text: str,
    mode: AssistMode,
    caller: policy.Caller,
    session_id: str | None = None,
    target: TargetRef | None = None,
    reply_to: int | None = None,
    option: int | None = None,
    adapter: LLMAdapter,
    cfg: Config,
    wait: bool = True,
) -> TurnResult | TurnTicket:
    """``turn_start`` в своей транзакции, затем ``turn_run`` (CLI и MCP).

    ``wait=False`` — исполнение уходит в ``background``, возвращается ``TurnTicket``.
    """

    def start() -> TurnTicket:
        with transactional(session_factory) as s:
            return turn_start(
                s, project_id, text=text, mode=mode, caller=caller, session_id=session_id,
                target=target, reply_to=reply_to, option=option, cfg=cfg,
            )  # fmt: skip

    ticket = await asyncio.to_thread(start)
    run = turn_run(session_factory, project_id, ticket.turn_id, adapter=adapter, cfg=cfg)
    if wait:
        return await run
    background.spawn(run, name=f"assist-turn-{ticket.turn_id}")
    return ticket
