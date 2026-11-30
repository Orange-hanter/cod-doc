"""Первая половина хода: проверки, сессия предмета, постановка (RFC 37 §13.1–§13.3, §22).

``turn_start`` синхронен, не зовёт LLM и не коммитит: поверхность коммитит транзакцию
и только потом запускает исполнение (ASI-023). Все отказы происходят до создания хода.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select

from cod_doc.domain.entities import (
    ASSIST_AUTHOR,
    AssistMessageKind,
    AssistMode,
    AssistSessionStatus,
    AssistStopped,
    AssistTurnStatus,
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

from . import audit, lens_context, policy, store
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
    from sqlalchemy.orm import Session

    from cod_doc.config import Config

    from .lenses import TargetInfo

__all__ = ["MAX_USER_TEXT", "TurnTicket", "cancel", "turn_start"]

MAX_USER_TEXT: Final = 8000
TITLE_CHARS: Final = 120
QUEUED_GRACE_S: Final = 5
#: Реплики, на которые отвечают выбором (секции E–F добавят remark и proposal).
_REPLYABLE: Final = (AssistMessageKind.CLARIFY.value,)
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


def _interrupt(
    session: Session, s: AssistSessionModel, turn: AssistTurnModel, now: datetime
) -> None:
    """Зависший ход → ``done/interrupted`` с репликой ``error`` (общее с ``recover_interrupted``)."""
    turn.status = AssistTurnStatus.DONE.value
    turn.stopped = AssistStopped.INTERRUPTED.value
    turn.finished_at = now
    store.append_message(
        session, s, turn=turn, role="agent", kind="error", author=ASSIST_AUTHOR,
        body="Ход прерван: исполнитель перестал отвечать.",
        payload={"code": "interrupted", "retryable": True}, now=now,
    )  # fmt: skip


def _reply_kind(
    session: Session, s: AssistSessionModel, reply_to: int, option: int | None
) -> tuple[str, str | None]:
    """Проверить ``reply_to``/``option``; вернуть (текст варианта или None)."""
    thread = store.messages(session, s)
    target = next((m for m in thread if m.seq == reply_to), None)
    if target is None or target.kind not in _REPLYABLE:
        raise ValueError(f"reply_to={reply_to}: нет реплики clarify с таким seq")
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
    session: Session, project_id: int, session_id: str | None, target: TargetRef | None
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


def _check_privacy(session: Session, project_id: int, info: TargetInfo, cfg: Config) -> None:
    pol = policy_for(session, project_id, cfg)
    ref = info.graph_ref or f"{info.kind}:{info.ref}"
    if info.kind in ("document", "section"):
        closed = lens_context.doc_refusal(session, project_id, info.ref.split("#", 1)[0], pol)
        if closed in ("llm-ignore", "restricted"):
            raise AssistPrivacyError(ref, closed)
    elif info.graph_ref is not None and llm_privacy.is_ignored(pol, ref):
        raise AssistPrivacyError(ref, "llm-ignore")


def turn_start(
    session: Session,
    project_id: int,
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
    owner = None
    if lens.name == "question":
        q = question_service.get(session, project_id, info.ref)
        owner = q.owner if q is not None else None
    allowed = policy.authorize(
        session, project_id, caller=caller, action="turn", lens=lens, mode=mode,
        question_owner=owner, cfg=cfg,
    )  # fmt: skip
    if not llm_gateway.is_available(cfg):
        raise AssistLLMUnavailableError("LLM не настроен: задайте API-ключ в /settings")
    _check_privacy(session, project_id, info, cfg)
    limits = policy.effective_limits(
        policy.policy_get(session, project_id, cfg=cfg),
        cfg,
        weak_role=allowed.requester_role in _WEAK_ROLES,
    )
    left = llm_spend.check(
        session, project_id, bucket="assist", actor=caller.author,
        project_day=limits.tokens_per_day, member_day=limits.tokens_per_member_day, now=now,
    )  # fmt: skip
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
        project_slug = session.scalars(
            select(ProjectModel.slug).where(ProjectModel.row_id == project_id)
        ).one()
        audit.emit(
            session, project_id, "assist.opened",
            scope=audit.scope_for(row.target_kind, row.target_ref, project_scope_id=project_slug),
            payload={
                "session_id": row.session_id, "lens": row.lens, "target": ref.kind + ":" + row.target_ref,
                "invoked_by": caller.author, "role": allowed.requester_role,
            },
        )  # fmt: skip

    active = store.active_turn(session, row)
    if active is not None:
        seen = active.heartbeat_at or active.started_at or active.created_at
        if _aware(seen) < now - timedelta(seconds=cfg.assist.heartbeat_stale_s):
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
        session, row, mode=mode.value, requested_by=caller.author,
        requester_role=allowed.requester_role, protocol=protocol, model=cfg.model,
        lite_model=llm_gateway.lite_model(cfg), now=now,
    )  # fmt: skip
    chips = [c["ref"] for c in row.context_json if not c.get("excluded") and c.get("ref")]
    payload: dict[str, Any] = {"mode": mode.value}
    if ref.selection:
        payload["selection"] = {"text": ref.selection, "anchor": ref.anchor}
    if reply_to is not None:
        payload |= {"reply_to": reply_to, "option": option}
    payload["context"] = chips
    msg = store.append_message(
        session, row, turn=turn, role="user", kind=kind, author=caller.author, body=clean,
        payload=payload, now=now,
    )  # fmt: skip
    return TurnTicket(row.session_id, turn.row_id, turn.turn_no, msg.seq, created)


def cancel(
    session: Session,
    project_id: int,
    session_id: str,
    turn_no: int,
    *,
    caller: policy.Caller,
    cfg: Config,
    now: datetime | None = None,
) -> bool:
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
        turn.status = AssistTurnStatus.DONE.value
        turn.stopped = AssistStopped.CANCELLED.value
        turn.finished_at = now
        store.append_message(
            session, row, turn=turn, role="agent", kind="error", author=ASSIST_AUTHOR,
            body="Ход отменён.", payload={"code": "cancelled", "retryable": False}, now=now,
        )  # fmt: skip
    session.flush()
    return True
