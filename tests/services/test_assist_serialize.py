"""ASI-025: словари serialize.* — одна форма для CLI --json и MCP, без default= в json.dumps."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

import tests.services.test_assist_turn_start as base
from cod_doc.domain.entities import AssistMode, AssistStopped, ContextChip
from cod_doc.infra.models import AssistTurnModel
from cod_doc.services import llm_spend
from cod_doc.services.assist_service import (
    TargetRef,
    TurnResult,
    gaps,
    policy,
    sessions,
    store,
    turn_start,
)
from cod_doc.services.assist_service import serialize as ser
from tests._json import as_json
from tests.services.test_assist_turn_start import (
    NOW,
    Q1,
    WRITER,
    _cfg,
)

factory, pid, s = base.factory, base.pid, base.s

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def test_dicts_are_json_serializable(s: Session, pid: ProjectId) -> None:
    ticket = turn_start(
        s, pid, text="Привет", mode=AssistMode.DISCUSS, caller=WRITER, target=Q1, cfg=_cfg(),
        now=NOW,
    )  # fmt: skip
    view = sessions.get(s, pid, ticket.session_id, caller=WRITER, cfg=_cfg())
    cfg = _cfg()
    left = llm_spend.check(
        s, pid, bucket="assist", actor="human:alice", project_day=10, member_day=5, now=NOW
    )
    result = TurnResult(
        ticket.session_id, 1, AssistMode.DISCUSS, AssistStopped.ANSWERED, view.messages, (), 3, 4,
        left,
    )  # fmt: skip
    turn = s.scalars(select(AssistTurnModel)).one()
    dicts = {
        "session": ser.session_to_dict(view.session),
        "turn": ser.turn_to_dict(store.to_turn(turn)),
        "message": ser.message_to_dict(view.messages[0]),
        "view": ser.view_to_dict(view),
        "context_item": ser.context_item_to_dict(view.context[0]),
        "gap_card": ser.gap_card_to_dict(gaps(s, pid, TargetRef("question", "Q-001"))),
        "policy": ser.policy_to_dict(policy.policy_get(s, pid, cfg=cfg)),
        "result": ser.turn_result_to_dict(result),
        "ticket": ser.ticket_to_dict(ticket),
    }
    for name, value in dicts.items():
        assert json.loads(json.dumps(value)) == value, name
    assert set(dicts["message"]) == {
        "seq",
        "role",
        "kind",
        "author",
        "body",
        "payload",
        "created_at",
    }
    shapes: dict[str, Any] = {
        "session": ser.SessionPayload,
        "turn": ser.TurnPayload,
        "message": ser.MessagePayload,
        "view": ser.SessionViewPayload,
        "context_item": ContextChip,
        "gap_card": ser.GapCardPayload,
        "policy": ser.PolicyPayload,
        "result": ser.TurnResultPayload,
        "ticket": ser.TicketPayload,
    }
    for name, shape in shapes.items():
        keys = set(dicts[name])
        hints = shape.__annotations__
        # под `from __future__ import annotations` NotRequired не виден в __required_keys__
        required = {k for k in shape.__required_keys__ if "NotRequired" not in str(hints[k])}
        assert required <= keys <= set(hints), name
    assert "body" not in dicts["context_item"]
    assert as_json(dicts)["session"]["target_kind"] == "question"
    assert as_json(dicts)["gap_card"]["gaps"], "у Q-001 без источников есть пробелы"
