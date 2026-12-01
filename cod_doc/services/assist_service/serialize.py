"""Словари для JSON: одна форма для CLI ``--json`` и MCP (RFC 37 §13.3).

Времена — ISO 8601, перечисления — значениями. Тело ``ContextItem.body`` не входит:
оно усечено под бюджет хода и нужно только промпту.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from datetime import datetime

    from cod_doc.domain.entities import AssistMessage, AssistPolicy, AssistSession, AssistTurn

    from .lens_context import ContextItem
    from .lenses import GapCard
    from .sessions import SessionView
    from .turns import TurnResult, TurnTicket


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def session_to_dict(s: AssistSession) -> dict[str, Any]:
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


def turn_to_dict(t: AssistTurn) -> dict[str, Any]:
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


def message_to_dict(m: AssistMessage) -> dict[str, Any]:
    return {
        "seq": m.seq,
        "role": m.role.value,
        "kind": m.kind.value,
        "author": m.author,
        "body": m.body,
        "payload": m.payload,
        "created_at": _iso(m.created_at),
    }


def context_item_to_dict(i: ContextItem) -> dict[str, Any]:
    return {
        "ref": i.ref,
        "source": i.source,
        "by": i.by,
        "excluded": i.excluded,
        "revision": i.revision,
        "tokens": i.tokens,
        "title": i.title,
    }


def view_to_dict(v: SessionView) -> dict[str, Any]:
    return {
        "session": session_to_dict(v.session),
        "messages": [message_to_dict(m) for m in v.messages],
        "context": [context_item_to_dict(i) for i in v.context],
        "active_turn": turn_to_dict(v.active_turn) if v.active_turn is not None else None,
        "pending_proposals": list(v.pending_proposals),
    }


def gap_card_to_dict(c: GapCard) -> dict[str, Any]:
    return {
        "target": {"kind": c.target.kind, "ref": c.target.ref},
        "lens": c.lens,
        "gaps": [
            {"rule": g.rule, "text": g.text, "ref": g.ref, "severity": g.severity} for g in c.gaps
        ],
    }


def policy_to_dict(p: AssistPolicy) -> dict[str, Any]:
    return {
        "access_level": p.access_level.value,
        "effective_level": p.effective_level.value if p.effective_level else None,
        "tokens_per_turn": p.tokens_per_turn,
        "tokens_per_day": p.tokens_per_day,
        "tokens_per_member_day": p.tokens_per_member_day,
        "changed_by": p.changed_by,
        "changed_at": _iso(p.changed_at),
    }


def ticket_to_dict(t: TurnTicket) -> dict[str, Any]:
    return {
        "session_id": t.session_id,
        "turn_no": t.turn_no,
        "user_seq": t.user_seq,
        "created_session": t.created_session,
    }


def turn_result_to_dict(r: TurnResult) -> dict[str, Any]:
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
