"""Операции над сессией вне хода: open, get, list, context_set, close, summarize (RFC 37 §13.3).

``close`` синхронна и детерминирована: готовый итог ей передаёт поверхность. Итог строит
``summarize`` — асинхронная, без открытой транзакции на время вызова LLM (§13.1).
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final

from sqlalchemy import delete, select

from cod_doc.domain.entities import (
    ASSIST_AUTHOR,
    AssistMessage,
    AssistMessageKind,
    AssistMode,
    AssistSession,
    AssistSessionStatus,
    AssistTurn,
)
from cod_doc.domain.relations import ENTITY_KINDS, RefSyntaxError, parse_ref
from cod_doc.infra.db import transactional
from cod_doc.infra.models import AssistMessageModel, AssistSessionModel, AssistTurnModel
from cod_doc.services import entity_ref, event_bus, llm_gateway, llm_spend, search_service

# По имени: гейт test_llm_single_gateway считает любой `.chat(…)` прямым вызовом адаптера.
from cod_doc.services.llm_gateway import chat as gateway_chat

from . import audit, policy, prompts, store
from .errors import AssistBusyError, AssistError, AssistSessionClosedError, AssistTargetError
from .lens_context import ContextItem, replay_gate, replayable
from .lenses import TargetRef, resolve_target
from .privacy import policy_for
from .turns import TITLE_CHARS, check_privacy, check_ref, question_owner, recover_interrupted

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.agent.adapters.base import LLMAdapter
    from cod_doc.config import Config
    from cod_doc.domain.entities import ContextChip
    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonValue
    from cod_doc.services.llm_privacy import PrivacyPolicy

__all__ = [
    "MAX_ATTACHED",
    "SessionView",
    "SweepResult",
    "close",
    "context_set",
    "get",
    "list_sessions",
    "open",
    "summarize",
    "sweep",
]

MAX_ATTACHED: Final = 12
SUMMARY_CHARS: Final = 2000
SUMMARY_MAX_TOKENS: Final = 400
_THREAD_CHARS: Final = 12000  # хвост треда для итога; начало сессии жертвуется первым
_FIRST_CHARS: Final = 200
_SUMMARY_KINDS: Final = (
    AssistMessageKind.TEXT.value,
    AssistMessageKind.REPLY.value,
    AssistMessageKind.CLARIFY.value,
    AssistMessageKind.PROPOSAL.value,
)


@dataclass(frozen=True, slots=True)
class SessionView:
    session: AssistSession
    messages: tuple[AssistMessage, ...]
    context: tuple[ContextItem, ...]
    active_turn: AssistTurn | None
    pending_proposals: tuple[str, ...]  # в фазе B пусто; заполняет ASI-038…ASI-040


def _row(session: Session, project_id: ProjectId, session_id: str) -> AssistSessionModel:
    row = store.session_by_id(session, project_id, session_id)
    if row is None:
        raise AssistTargetError("session", session_id)
    return row


def _last_turn(session: Session, row: AssistSessionModel) -> AssistTurnModel | None:
    return session.scalars(
        select(AssistTurnModel)
        .where(AssistTurnModel.session_id == row.row_id)
        .order_by(AssistTurnModel.turn_no.desc())
    ).first()


def open(
    session: Session,
    project_id: ProjectId,
    *,
    target: TargetRef,
    caller: policy.Caller,
    cfg: Config,
    now: datetime | None = None,
) -> AssistSession:
    """Сессия предмета без реплики: get-or-create; событие ``assist.opened`` — только при создании."""
    now = now or datetime.now(UTC)
    lens, info = resolve_target(session, project_id, target)
    allowed = policy.authorize(
        session, project_id, caller=caller, action="turn", lens=lens, mode=AssistMode.DISCUSS,
        question_owner=question_owner(session, project_id, lens.name, info), cfg=cfg,
    )  # fmt: skip
    check_privacy(session, project_id, info, cfg)
    row, created = store.get_or_create_open_session(
        session, project_id, kind=info.kind, ref=info.ref, uid=info.uid, lens=lens.name,
        author=caller.author, title=info.title[:TITLE_CHARS],
        context=[{"ref": info.graph_ref, "source": "target", "by": ASSIST_AUTHOR, "excluded": False}],
        now=now,
    )  # fmt: skip
    if created:
        audit.emit_opened(
            session, row, invoked_by=caller.author, role=allowed.requester_role,
            project_slug=store.project_slug(session, project_id),
        )  # fmt: skip
    return store.to_session(row)


def _items(row: AssistSessionModel) -> tuple[ContextItem, ...]:
    return tuple(
        ContextItem(
            c["ref"],
            c["source"],
            c.get("by") or ASSIST_AUTHOR,
            excluded=bool(c.get("excluded")),
            revision=c.get("revision"),
            tokens=c.get("tokens") or 0,
            title=c.get("title"),
        )
        for c in row.context_json
    )


def get(
    session: Session,
    project_id: ProjectId,
    session_id: str,
    *,
    caller: policy.Caller,
    cfg: Config,
    after_seq: int = 0,
    include_steps: bool = False,
) -> SessionView:
    policy.authorize(session, project_id, caller=caller, action="view", cfg=cfg)
    row = _row(session, project_id, session_id)
    kinds = [k.value for k in AssistMessageKind if include_steps or k is not AssistMessageKind.STEP]
    active = store.active_turn(session, row)
    return SessionView(
        session=store.to_session(row),
        messages=tuple(
            store.to_message(m)
            for m in store.messages(session, row, after_seq=after_seq, kinds=kinds)
        ),
        context=_items(row),
        active_turn=store.to_turn(active) if active is not None else None,
        pending_proposals=(),
    )


def list_sessions(
    session: Session,
    project_id: ProjectId,
    *,
    caller: policy.Caller,
    cfg: Config,
    target: TargetRef | None = None,
    status: str | None = None,
    author: str | None = None,
    limit: int = 20,
) -> list[AssistSession]:
    policy.authorize(session, project_id, caller=caller, action="view", cfg=cfg)
    stmt = select(AssistSessionModel).where(AssistSessionModel.project_id == project_id)
    if target is not None:
        stmt = stmt.where(
            AssistSessionModel.target_kind == target.kind,
            AssistSessionModel.target_ref == target.ref,
        )
    if status is not None:
        stmt = stmt.where(AssistSessionModel.status == AssistSessionStatus(status).value)
    if author is not None:
        stmt = stmt.where(AssistSessionModel.author == author)
    stmt = stmt.order_by(AssistSessionModel.updated_at.desc(), AssistSessionModel.row_id.desc())
    return [store.to_session(m) for m in session.scalars(stmt.limit(limit))]


def own_project_session_id(
    session: Session, project_id: ProjectId, *, caller: policy.Caller, cfg: Config
) -> str | None:
    """Открытая сессия ``project`` вызывающего — та, в которую запишет его ход (ASI-076).

    Сессия ``project`` своя у каждого автора: чужая не показывается, даже открытая.
    """
    policy.authorize(session, project_id, caller=caller, action="view", cfg=cfg)
    row = store.own_project_session(session, project_id, caller.author, datetime.now(UTC))
    return row.session_id if row is not None else None


def _new_chip(
    session: Session, project_id: ProjectId, raw: str, caller: policy.Caller, cfg: Config
) -> ContextChip:
    try:
        parsed = parse_ref(raw)
    except RefSyntaxError as exc:
        raise AssistTargetError("", raw, str(exc)) from None
    if parsed.kind not in ENTITY_KINDS:
        raise AssistTargetError(
            parsed.kind.value, parsed.key, "у code/url/design нет чипа контекста"
        )
    hit = entity_ref.resolve_many(session, project_id, [parsed]).get(parsed)
    if hit is None:
        raise AssistTargetError(parsed.kind.value, parsed.key)
    check_ref(session, project_id, str(parsed), cfg)
    return {
        "ref": str(parsed), "source": "attached", "by": caller.author, "excluded": False,
        "revision": None, "tokens": 0, "title": hit.title,
    }  # fmt: skip


def context_set(
    session: Session,
    project_id: ProjectId,
    session_id: str,
    *,
    caller: policy.Caller,
    cfg: Config,
    add: Sequence[str] = (),
    remove: Sequence[str] = (),
) -> tuple[ContextItem, ...]:
    """Чипы контекста: ``add`` прикладывает, ``remove`` снимает (чип линзы — ``excluded``)."""
    row = _row(session, project_id, session_id)
    last = _last_turn(session, row)
    policy.authorize(
        session, project_id, caller=caller, action="context",
        turn_requested_by=last.requested_by if last is not None else None, cfg=cfg,
    )  # fmt: skip
    if row.status != AssistSessionStatus.OPEN.value:
        raise AssistSessionClosedError(session_id)
    chips = [c.copy() for c in row.context_json]
    for ref in remove:
        chip = next((c for c in chips if c["ref"] == ref), None)
        if chip is None:
            raise ValueError(f"remove: чипа {ref!r} нет в сессии")
        if chip["source"] == "target":
            raise ValueError(f"remove: предмет {ref!r} снять нельзя")
        if chip["source"] == "attached":
            chips.remove(chip)
        else:
            chip["excluded"] = True
    for raw in add:
        chip = _new_chip(session, project_id, raw, caller, cfg)
        have = next((c for c in chips if c["ref"] == chip["ref"]), None)
        if have is not None:
            have["excluded"] = False  # вернуть снятый чип; у действующего — без изменений
        elif sum(c["source"] == "attached" for c in chips) >= MAX_ATTACHED:
            raise ValueError(f"add: не больше {MAX_ATTACHED} приложенных источников")
        else:
            chips.append(chip)
    row.context_json = chips  # присваивание: мутацию JSON на месте SQLAlchemy не видит
    session.flush()
    event_bus.queue_emit(
        session, store.project_slug(session, project_id), "assist.context_changed",
        session_id=session_id,
    )  # fmt: skip
    return _items(row)


def _deterministic_summary(session: Session, row: AssistSessionModel) -> str:
    first = next(iter(store.messages(session, row, kinds=[AssistMessageKind.TEXT.value])), None)
    stopped = Counter(
        s
        for s in session.scalars(
            select(AssistTurnModel.stopped).where(AssistTurnModel.session_id == row.row_id)
        )
        if s
    )
    by_stop = ", ".join(f"{k}: {n}" for k, n in sorted(stopped.items())) or "нет"
    head = first.body[:_FIRST_CHARS] if first is not None else row.title
    # shortcut: фаза B без предложений — счётчики нули; считать по approval в ASI-038…ASI-040
    return (
        f"{head}. Ходов: {sum(stopped.values())} ({by_stop}). Предложений: принято 0, отклонено 0."
    )


def _close(
    session: Session,
    row: AssistSessionModel,
    *,
    summary: str | None,
    closed_by: str,
    now: datetime,
    cfg: Config,
) -> None:
    """Общая запись закрытия для ``close`` и ``sweep``: итог, реплика ``summary``, событие, индекс."""
    text = (summary or "").strip()[:SUMMARY_CHARS] or _deterministic_summary(session, row)
    row.status = AssistSessionStatus.CLOSED
    row.closed_at = now
    row.summary = text
    store.append_message(
        session, row, turn=None, role="agent", kind="summary", author=ASSIST_AUTHOR, body=text,
        now=now,
    )  # fmt: skip
    audit.emit_closed(
        session, row, closed_by=closed_by, applied=0, denied=0,
        project_slug=store.project_slug(session, row.project_id),
    )  # fmt: skip
    level = policy.policy_get(session, row.project_id, cfg=cfg).effective_level
    search_service.index_assist_session(session, row, assist_level=level)


def close(
    session: Session,
    project_id: ProjectId,
    session_id: str,
    *,
    caller: policy.Caller,
    cfg: Config,
    summary: str | None = None,
    now: datetime | None = None,
) -> AssistSession:
    now = now or datetime.now(UTC)
    row = _row(session, project_id, session_id)
    policy.authorize(
        session, project_id, caller=caller, action="close", turn_requested_by=row.author, cfg=cfg
    )
    if row.status != AssistSessionStatus.OPEN.value:
        raise AssistSessionClosedError(session_id)
    active = store.active_turn(session, row)
    if active is not None:
        raise AssistBusyError(active.turn_no, active.requested_by)
    _close(session, row, summary=summary, closed_by=caller.author, now=now, cfg=cfg)
    return store.to_session(row)


async def summarize(
    session_factory: sessionmaker[Session],
    project_id: ProjectId,
    session_id: str,
    *,
    caller: policy.Caller,
    adapter: LLMAdapter,
    cfg: Config,
) -> str | None:
    """Итог сессии моделью ``lite``; ``None`` — бюджет исчерпан или шлюз отказал.

    ``close`` тогда соберёт итог сам. Расход пишется на ``caller`` (тот, кто закрывает).
    Предмет, ставший закрытым или удалённый, — тоже ``None``; реплики, чьи источники с тех
    пор закрыты или не записаны, в запрос не идут (ASI-089).
    """

    def read() -> tuple[str, str, PrivacyPolicy] | None:
        with transactional(session_factory) as s:
            row = _row(s, project_id, session_id)
            policy.authorize(
                s, project_id, caller=caller, action="close", turn_requested_by=row.author, cfg=cfg
            )
            who = caller.spend_actor
            limits = policy.effective_limits(
                policy.policy_get(s, project_id, cfg=cfg), cfg, weak_role=False
            )
            left = llm_spend.check(
                s, project_id, bucket="assist", actor=who,
                project_day=limits.tokens_per_day, member_day=limits.tokens_per_member_day,
            )  # fmt: skip
            if left.scope_below(SUMMARY_MAX_TOKENS) is not None:
                return None
            try:
                _, info = resolve_target(
                    s, project_id, TargetRef.parse(f"{row.target_kind}:{row.target_ref}")
                )
                check_privacy(s, project_id, info, cfg)
            except AssistError:
                return None
            privacy = policy_for(s, project_id, cfg)
            is_open = replay_gate(s, project_id, privacy)
            msgs = store.messages(s, row, kinds=_SUMMARY_KINDS)
            by_seq = {m.seq: m for m in msgs}
            thread = "\n\n".join(
                f"[{m.author}] {m.body}" for m in msgs if replayable(m, by_seq, is_open) is not None
            )
            return who, thread[-_THREAD_CHARS:], privacy

    read_result = await asyncio.to_thread(read)
    if read_result is None or not read_result[1]:
        return None
    who, thread, privacy = read_result
    spent: list[llm_spend.Usage] = []
    ctx = llm_gateway.GatewayContext(
        privacy, spend=spent.append, timeout_s=cfg.assist.call_timeout_s
    )
    try:
        reply = await gateway_chat(
            adapter, ctx,
            [{"role": "system", "content": prompts.load("summary.md")},
             {"role": "user", "content": thread}],
            model=llm_gateway.lite_model(cfg), max_tokens=SUMMARY_MAX_TOKENS, reasoning="off",
        )  # fmt: skip
    except llm_gateway.LLMGatewayError:
        return None
    finally:
        record = llm_spend.recorder(session_factory, project_id, bucket="assist", actor=who)
        await asyncio.to_thread(lambda: [record(u) for u in spent])
    return (reply.message.content or "").strip() or None


@dataclass(frozen=True, slots=True)
class SweepResult:
    closed: int = 0
    abandoned: int = 0
    deleted_sessions: int = 0
    deleted_steps: int = 0
    trimmed_evidence: int = 0
    interrupted: int = 0


_FINISHED_STOPS: Final = ("answered", "clarify", "max_steps")


def _slim_evidence(payload: object) -> list[JsonValue] | None:
    """``[{id, ref, revision}]``; ``None`` — сводить уже нечего."""
    if not isinstance(payload, list):
        return None
    slim: list[JsonValue] = [
        {k: e.get(k) for k in ("id", "ref", "revision")} for e in payload if isinstance(e, dict)
    ]
    return None if slim == payload else slim


def sweep(
    session: Session, project_id: ProjectId, *, cfg: Config, now: datetime | None = None
) -> SweepResult:
    """Закрыть простаивающие сессии, удалить просроченные, ужать служебные реплики (§12.5).

    Одна транзакция вызывающего; повторный прогон на тех же данных даёт нули.
    Сессии удалённого предмета сюда не относятся: их удаляет ``target_handlers``.
    """
    now = now or datetime.now(UTC)
    keep = cfg.assist.retention
    interrupted = recover_interrupted(session, cfg=cfg, project_id=project_id, now=now)
    in_project = AssistSessionModel.project_id == project_id

    closed = abandoned = 0
    idle = select(AssistSessionModel).where(
        in_project,
        AssistSessionModel.status == AssistSessionStatus.OPEN.value,
        AssistSessionModel.updated_at < now - timedelta(hours=keep.idle_close_hours),
    )
    for row in list(session.scalars(idle)):
        if store.active_turn(session, row) is not None:
            continue
        finished = session.scalars(
            select(AssistTurnModel.row_id).where(
                AssistTurnModel.session_id == row.row_id,
                AssistTurnModel.status == "done",
                AssistTurnModel.stopped.in_(_FINISHED_STOPS),
            )
        ).first()
        if finished is not None:
            _close(session, row, summary=None, closed_by="system", now=now, cfg=cfg)
            closed += 1
        else:
            row.status = AssistSessionStatus.ABANDONED
            row.closed_at = now
            abandoned += 1

    expired = select(AssistSessionModel).where(
        in_project,
        (
            (AssistSessionModel.status == AssistSessionStatus.ABANDONED.value)
            & (AssistSessionModel.closed_at < now - timedelta(days=keep.abandoned_days))
        )
        | (
            (AssistSessionModel.status == AssistSessionStatus.CLOSED.value)
            & (AssistSessionModel.lens == "project")
            & (AssistSessionModel.closed_at < now - timedelta(days=keep.project_lens_days))
        ),
    )
    doomed = list(session.scalars(expired))
    for row in doomed:
        search_service.unindex_assist_session(
            session, project_id=project_id, session_id=row.session_id
        )
        store.delete_session(session, row)

    old = select(AssistSessionModel.row_id).where(
        in_project,
        AssistSessionModel.status == AssistSessionStatus.CLOSED.value,
        AssistSessionModel.closed_at < now - timedelta(days=keep.steps_days),
    )
    steps = session.execute(
        delete(AssistMessageModel)
        .where(AssistMessageModel.session_id.in_(old), AssistMessageModel.kind == "step")
        .execution_options(synchronize_session=False)
    )
    trimmed = 0
    for msg in session.scalars(
        select(AssistMessageModel).where(
            AssistMessageModel.session_id.in_(old), AssistMessageModel.kind == "evidence"
        )
    ):
        if (slim := _slim_evidence(msg.payload_json)) is not None:
            msg.payload_json = slim  # присваивание: мутацию JSON на месте SQLAlchemy не видит
            trimmed += 1
    session.flush()
    return SweepResult(
        closed, abandoned, len(doomed), getattr(steps, "rowcount", 0) or 0, trimmed, interrupted
    )
