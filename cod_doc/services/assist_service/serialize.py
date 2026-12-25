"""Словари для JSON: одна форма для CLI ``--json`` и MCP (RFC 37 §13.3).

Времена — ISO 8601, перечисления — значениями. Тело ``ContextItem.body`` не входит:
оно усечено под бюджет хода и нужно только промпту.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NotRequired, TypedDict

# Рантайм-импорт: FastMCP разрешает аннотации TypedDict при регистрации тулов.
from cod_doc.domain.entities import AssistPayload, ContextChip  # noqa: TC001

if TYPE_CHECKING:
    from datetime import datetime

    from cod_doc.domain.entities import AssistMessage, AssistPolicy, AssistSession, AssistTurn

    from .lens_context import ContextItem
    from .lenses import GapCard
    from .policy import Limits
    from .sessions import SessionView
    from .turns import TurnResult, TurnTicket


class SessionPayload(TypedDict):
    session_id: str
    target_kind: str
    target_ref: str
    lens: str
    status: str
    author: str
    title: str
    summary: str | None
    tokens_in: int
    tokens_out: int
    created_at: str | None
    updated_at: str | None
    closed_at: str | None


class TurnPayload(TypedDict):
    turn_no: int
    mode: str
    status: str
    stopped: str | None
    requested_by: str
    requester_role: str
    steps: int
    llm_calls: int
    tokens_in: int
    tokens_out: int
    cancel_requested: bool
    error_code: str | None
    created_at: str | None
    started_at: str | None
    finished_at: str | None


class MessagePayload(TypedDict):
    seq: int
    role: str
    kind: str
    author: str
    body: str
    payload: AssistPayload | None
    created_at: str | None


class SessionViewPayload(TypedDict):
    session: SessionPayload
    messages: list[MessagePayload]
    context: list[ContextChip]
    active_turn: TurnPayload | None
    pending_proposals: list[str]


class GapTargetPayload(TypedDict):
    kind: str
    ref: str


class GapPayload(TypedDict):
    rule: str
    text: str
    ref: str | None
    severity: str


class GapCardPayload(TypedDict):
    target: GapTargetPayload
    lens: str
    gaps: list[GapPayload]


class LimitsPayload(TypedDict):
    tokens_per_turn: int
    tokens_per_day: int
    tokens_per_member_day: int


class PolicyPayload(TypedDict):
    access_level: str
    effective_level: str | None
    tokens_per_turn: int | None
    tokens_per_day: int | None
    tokens_per_member_day: int | None
    changed_by: str
    changed_at: str | None
    limits: NotRequired[LimitsPayload]


class TicketPayload(TypedDict):
    session_id: str
    turn_no: int
    user_seq: int
    created_session: bool
    turn_id: NotRequired[int]


class RemarkPayload(TypedDict):
    rule: object
    severity: object
    ref: object
    text: str


class BudgetLeftPayload(TypedDict):
    project: int | None
    member: int | None
    resets_at: str | None


class TurnResultPayload(TypedDict):
    session_id: str
    turn_no: int
    mode: str
    stopped: str | None
    messages: list[MessagePayload]
    proposals: list[str]
    remarks: list[RemarkPayload]
    tokens_in: int
    tokens_out: int
    budget_left: BudgetLeftPayload


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def session_to_dict(s: AssistSession) -> SessionPayload:
    return {
        "session_id": s.session_id,
        "target_kind": s.target_kind.value,
        "target_ref": s.target_ref,
        "lens": s.lens,
        "status": s.status.value,
        "author": s.author,
        "title": s.title,
        "summary": s.summary,
        "tokens_in": s.tokens_in,
        "tokens_out": s.tokens_out,
        "created_at": _iso(s.created_at),
        "updated_at": _iso(s.updated_at),
        "closed_at": _iso(s.closed_at),
    }


def turn_to_dict(t: AssistTurn) -> TurnPayload:
    return {
        "turn_no": t.turn_no,
        "mode": t.mode.value,
        "status": t.status.value,
        "stopped": t.stopped.value if t.stopped else None,
        "requested_by": t.requested_by,
        "requester_role": t.requester_role,
        "steps": t.steps,
        "llm_calls": t.llm_calls,
        "tokens_in": t.tokens_in,
        "tokens_out": t.tokens_out,
        "cancel_requested": t.cancel_requested,
        "error_code": t.error_code,
        "created_at": _iso(t.created_at),
        "started_at": _iso(t.started_at),
        "finished_at": _iso(t.finished_at),
    }


def message_to_dict(m: AssistMessage) -> MessagePayload:
    return {
        "seq": m.seq,
        "role": m.role.value,
        "kind": m.kind.value,
        "author": m.author,
        "body": m.body,
        "payload": m.payload,
        "created_at": _iso(m.created_at),
    }


def context_item_to_dict(i: ContextItem) -> ContextChip:
    return {
        "ref": i.ref,
        "source": i.source,
        "by": i.by,
        "excluded": i.excluded,
        "revision": i.revision,
        "tokens": i.tokens,
        "title": i.title,
    }


def view_to_dict(v: SessionView) -> SessionViewPayload:
    return {
        "session": session_to_dict(v.session),
        "messages": [message_to_dict(m) for m in v.messages],
        "context": [context_item_to_dict(i) for i in v.context],
        "active_turn": turn_to_dict(v.active_turn) if v.active_turn is not None else None,
        "pending_proposals": list(v.pending_proposals),
    }


def gap_card_to_dict(c: GapCard) -> GapCardPayload:
    return {
        "target": {"kind": c.target.kind, "ref": c.target.ref},
        "lens": c.lens,
        "gaps": [
            {"rule": g.rule, "text": g.text, "ref": g.ref, "severity": g.severity} for g in c.gaps
        ],
    }


def policy_to_dict(p: AssistPolicy) -> PolicyPayload:
    return {
        "access_level": p.access_level.value,
        "effective_level": p.effective_level.value if p.effective_level else None,
        "tokens_per_turn": p.tokens_per_turn,
        "tokens_per_day": p.tokens_per_day,
        "tokens_per_member_day": p.tokens_per_member_day,
        "changed_by": p.changed_by,
        "changed_at": _iso(p.changed_at),
    }


def limits_to_dict(limits: Limits) -> LimitsPayload:
    return {
        "tokens_per_turn": limits.tokens_per_turn,
        "tokens_per_day": limits.tokens_per_day,
        "tokens_per_member_day": limits.tokens_per_member_day,
    }


def ticket_to_dict(t: TurnTicket) -> TicketPayload:
    return {
        "session_id": t.session_id,
        "turn_no": t.turn_no,
        "user_seq": t.user_seq,
        "created_session": t.created_session,
    }


def turn_result_to_dict(r: TurnResult) -> TurnResultPayload:
    return {
        "session_id": r.session_id,
        "turn_no": r.turn_no,
        "mode": r.mode.value,
        "stopped": r.stopped.value if r.stopped else None,
        "messages": [message_to_dict(m) for m in r.messages],
        "proposals": list(r.proposals),
        # замечания хода (режим check): у правил — rule, у модели — None
        "remarks": [
            {
                "rule": m.payload.get("rule"),
                "severity": m.payload.get("severity"),
                "ref": m.payload.get("ref"),
                "text": m.body,
            }
            for m in r.messages
            if m.kind.value == "remark" and isinstance(m.payload, dict)
        ],
        "tokens_in": r.tokens_in,
        "tokens_out": r.tokens_out,
        "budget_left": {
            "project": r.budget_left.project,
            "member": r.budget_left.member,
            "resets_at": _iso(r.budget_left.resets_at),
        },
    }
