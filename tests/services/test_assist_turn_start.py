"""ASI-022: turn_start и cancel — все отказы до расхода токенов (RFC 37 §13.1–§13.3, §22)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select

from cod_doc.config import Config
from cod_doc.domain.entities import (
    AssistMode,
    AssistSessionStatus,
    AssistStopped,
    AssistTurnStatus,
    DocumentStatus,
    DocumentType,
    Sensitivity,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    ActivityEventModel,
    AssistMessageModel,
    AssistPolicyModel,
    AssistSessionModel,
    AssistTurnModel,
    ProjectModel,
)
from cod_doc.services import doc_service, llm_spend, question_service, request_identity
from cod_doc.services import llm_gateway as gw
from cod_doc.services.assist_service import (
    AssistAccessError,
    AssistBudgetError,
    AssistBusyError,
    AssistDisabledError,
    AssistLLMUnavailableError,
    AssistPrivacyError,
    AssistSessionClosedError,
    TargetRef,
    TurnTicket,
    cancel,
    policy,
    store,
    turn_start,
)
from cod_doc.services.assist_service.policy import Caller
from tests._json import as_json

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
Q1 = TargetRef("question", "Q-001")
WRITER = Caller("human:alice", "writer", frozenset({"alice"}))
BOB = Caller("human:bob", "writer", frozenset({"bob"}))
ADMIN = Caller("human:root", "admin", frozenset({"root"}))
LOCAL = Caller("human:op", None, frozenset())


def _cfg(**kw: Any) -> Config:
    cfg = Config(api_key="k", **kw)
    cfg.privacy.ignore = {"p": ["doc:secret/*"]}
    return cfg


def _doc(s: Session, pid: ProjectId, key: str, sens: Sensitivity = Sensitivity.INTERNAL) -> None:
    doc_service.create(
        s,
        project_id=pid,
        doc_key=key,
        title=key,
        type=DocumentType.MODULE_SPEC,
        status=DocumentStatus.ACTIVE,
        author="human:alice",
        path=f"{key}.md",
        sensitivity=sens,
        owner="human:alice",
        reindex=False,
    )


@pytest.fixture
def factory(engine_with_schema: Any) -> sessionmaker[Session]:
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Any) -> int:
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        for qid, owner in (("Q-001", "alice"), ("Q-002", "carol")):
            question_service.create(
                s,
                project_id=p.row_id,
                title=qid,
                question="?",
                author="human:alice",
                question_id=qid,
                owner=owner,
            )
        _doc(s, p.row_id, "d/open")
        _doc(s, p.row_id, "secret/x")
        _doc(s, p.row_id, "d/restricted", Sensitivity.RESTRICTED)
        return p.row_id


@pytest.fixture
def s(factory: sessionmaker[Session], pid: ProjectId) -> Iterator[Session]:
    with transactional(factory) as session:
        yield session


def _start(s: Session, pid: ProjectId, text: str = "Привет", **kw: Any) -> TurnTicket:
    kw.setdefault("mode", AssistMode.DISCUSS)
    kw.setdefault("caller", WRITER)
    kw.setdefault("cfg", _cfg())
    kw.setdefault("now", NOW)
    if "session_id" not in kw:
        kw.setdefault("target", Q1)
    return turn_start(s, pid, text=text, **kw)


def _finish(s: Session, ticket: TurnTicket) -> None:
    t = s.get(AssistTurnModel, ticket.turn_id)
    assert t is not None
    t.status, t.stopped, t.finished_at = AssistTurnStatus.DONE, AssistStopped.ANSWERED, NOW
    s.flush()


def _count(s: Session, model: Any) -> int:
    return s.scalar(select(func.count()).select_from(model)) or 0


def test_creates_session_turn_and_user_message(s: Session, pid: ProjectId) -> None:
    long = "я" * 200
    ticket = _start(s, pid, long)
    assert ticket == TurnTicket(ticket.session_id, ticket.turn_id, 1, 1, True)
    row = s.scalars(select(AssistSessionModel)).one()
    assert (row.status, row.lens, row.title) == ("open", "question", long[:120])
    turn = s.scalars(select(AssistTurnModel)).one()
    assert (turn.status, turn.mode, turn.requested_by, turn.requester_role) == (
        "queued",
        "discuss",
        "human:alice",
        "writer",
    )
    msg = s.scalars(select(AssistMessageModel)).one()
    assert (msg.role, msg.kind, msg.seq, msg.turn_id) == ("user", "text", 1, turn.row_id)
    assert msg.payload_json == {"mode": "discuss", "context": ["question:Q-001"]}


def test_second_turn_in_session_is_busy(s: Session, pid: ProjectId) -> None:
    _start(s, pid)
    with pytest.raises(AssistBusyError) as ei:
        _start(s, pid, caller=BOB)
    assert (ei.value.turn_no, ei.value.requested_by) == (1, "human:alice")
    assert _count(s, AssistMessageModel) == 1


def test_reuses_open_session_of_target(s: Session, pid: ProjectId) -> None:
    first = _start(s, pid)
    _finish(s, first)
    second = _start(s, pid, caller=BOB)
    assert (second.created_session, second.turn_no, second.session_id) == (
        False,
        2,
        first.session_id,
    )
    assert second.user_seq == 2


def test_exactly_one_of_session_or_target(s: Session, pid: ProjectId) -> None:
    ticket = _start(s, pid)
    _finish(s, ticket)
    with pytest.raises(ValueError, match="session_id"):
        _start(s, pid, session_id=ticket.session_id, target=Q1)
    with pytest.raises(ValueError, match="session_id"):
        _start(s, pid, target=None)
    row = s.scalars(select(AssistSessionModel)).one()
    row.status = AssistSessionStatus.CLOSED
    s.flush()
    with pytest.raises(AssistSessionClosedError):
        _start(s, pid, session_id=ticket.session_id)


def test_text_validation(s: Session, pid: ProjectId) -> None:
    with pytest.raises(ValueError, match="text"):
        _start(s, pid, "   ")
    with pytest.raises(ValueError, match="text"):
        _start(s, pid, "x" * 8001)
    assert _count(s, AssistSessionModel) == 0


def test_reader_on_foreign_question_denied(s: Session, pid: ProjectId) -> None:
    reader = Caller("human:alice", "reader", frozenset({"alice"}))
    with pytest.raises(AssistAccessError):
        _start(s, pid, caller=reader, target=TargetRef("question", "Q-002"))
    assert _count(s, AssistSessionModel) == _count(s, AssistTurnModel) == 0
    assert _count(s, AssistMessageModel) == 0


def test_budget_exhausted_before_turn(s: Session, pid: ProjectId) -> None:
    llm_spend.record(
        s, pid, bucket="assist", actor="human:alice", tokens_in=1_000_000, tokens_out=0, now=NOW
    )
    with pytest.raises(AssistBudgetError) as ei:
        _start(s, pid)
    assert ei.value.scope == "member"
    assert ei.value.resets_at == datetime(2026, 12, 1, tzinfo=UTC)
    llm_spend.record(
        s, pid, bucket="assist", actor="human:zed", tokens_in=2_000_000, tokens_out=0, now=NOW
    )
    with pytest.raises(AssistBudgetError) as ei:
        _start(s, pid, caller=BOB)
    assert ei.value.scope == "project"
    assert _count(s, AssistTurnModel) == _count(s, AssistSessionModel) == 0


def test_member_budget_is_shared_by_authors_of_one_token(s: Session, pid: ProjectId) -> None:
    human = Caller("human:alice", "writer", frozenset({"alice", "alice/bot"}), "member:u1")
    agent = Caller("agent:alice/bot", "writer", frozenset({"alice", "alice/bot"}), "member:u1")
    llm_spend.record(
        s, pid, bucket="assist", actor="member:u1", tokens_in=1_000_000, tokens_out=0, now=NOW
    )
    for caller in (human, agent):
        with pytest.raises(AssistBudgetError) as ei:
            _start(s, pid, caller=caller)
        assert ei.value.scope == "member"


def test_bound_caller_member_is_token_owner_not_author() -> None:
    ident = request_identity.Identity(
        "uid-1", "alice", "human", "t", {"alice": "human", "alice/bot": "agent"},
        {"p-uid": "writer"},
    )  # fmt: skip
    with request_identity.bind(ident):
        request_identity.enter_project("p-uid", "p")
        a = policy.caller_from_request("human:alice")
        b = policy.caller_from_request("agent:alice/bot")
    assert a.member == b.member == "member:uid-1"
    assert a.author != b.author
    assert LOCAL.spend_actor == "human:op"


def test_target_under_llm_ignore(s: Session, pid: ProjectId) -> None:
    with pytest.raises(AssistPrivacyError) as ei:
        _start(s, pid, target=TargetRef("document", "secret/x"))
    assert ei.value.reason == "llm-ignore"
    with pytest.raises(AssistPrivacyError) as ei:
        _start(s, pid, target=TargetRef("document", "d/restricted"))
    assert ei.value.reason == "restricted"
    assert _count(s, AssistSessionModel) == 0


def test_llm_not_configured(s: Session, pid: ProjectId) -> None:
    assert not gw.is_available(Config(api_key=""))
    with pytest.raises(AssistLLMUnavailableError):
        _start(s, pid, cfg=Config(api_key=""))
    assert _count(s, AssistSessionModel) == 0


def test_access_level_off(s: Session, pid: ProjectId) -> None:
    s.add(AssistPolicyModel(project_id=pid, access_level="off", changed_by="x"))
    s.flush()
    with pytest.raises(AssistDisabledError):
        _start(s, pid)


def _clarify(s: Session, ticket: TurnTicket) -> None:
    _finish(s, ticket)
    row = s.scalars(select(AssistSessionModel)).one()
    store.append_message(
        s, row, turn=None, role="agent", kind="clarify", author="agent:assist",
        body="Что?", payload={"options": ["a", "b"]}, now=NOW,
    )  # fmt: skip


def test_reply_to_remark_is_plain_text_turn(s: Session, pid: ProjectId) -> None:
    """ASI-080: «Сгенерировать правку» ссылается на замечание; реплика — text, повтор можно."""
    first = _start(s, pid)
    _finish(s, first)
    row = s.scalars(select(AssistSessionModel)).one()
    store.append_message(
        s, row, turn=None, role="tool", kind="remark", author="agent:assist",
        body="Пустая секция.", payload={"severity": "warn"}, now=NOW,
    )  # fmt: skip
    with pytest.raises(ValueError, match="option"):
        _start(s, pid, session_id=first.session_id, reply_to=2, option=0)
    for _ in range(2):
        ticket = _start(s, pid, "правка", session_id=first.session_id, reply_to=2)
        msg = s.scalars(
            select(AssistMessageModel).where(AssistMessageModel.seq == ticket.user_seq)
        ).one()
        assert (msg.kind, as_json(msg.payload_json)["reply_to"]) == ("text", 2)
        _finish(s, ticket)


def test_reply_to_must_point_to_clarify(s: Session, pid: ProjectId) -> None:
    first = _start(s, pid)
    _clarify(s, first)  # seq 2 — clarify, seq 1 — text
    with pytest.raises(ValueError, match="reply_to"):
        _start(s, pid, session_id=first.session_id, reply_to=1)
    with pytest.raises(ValueError, match="reply_to"):
        _start(s, pid, session_id=first.session_id, reply_to=99)
    with pytest.raises(ValueError, match="option"):
        _start(s, pid, session_id=first.session_id, reply_to=2, option=2)
    ticket = _start(s, pid, "b", session_id=first.session_id, reply_to=2, option=1)
    msg = s.scalars(
        select(AssistMessageModel).where(AssistMessageModel.seq == ticket.user_seq)
    ).one()
    assert (
        msg.kind,
        as_json(msg.payload_json)["reply_to"],
        as_json(msg.payload_json)["option"],
    ) == (
        "reply",
        2,
        1,
    )
    _finish(s, ticket)
    with pytest.raises(ValueError, match="reply_to"):  # на clarify уже отвечено
        _start(s, pid, session_id=first.session_id, reply_to=2, option=0)


def test_stale_active_turn_is_recovered_on_entry(s: Session, pid: ProjectId) -> None:
    first = _start(s, pid)
    turn = s.get(AssistTurnModel, first.turn_id)
    assert turn is not None
    turn.status, turn.started_at = AssistTurnStatus.RUNNING, NOW - timedelta(seconds=500)
    turn.heartbeat_at = NOW - timedelta(seconds=121)
    s.flush()
    second = _start(s, pid, caller=BOB)
    assert second.turn_no == 2
    s.refresh(turn)
    assert (turn.status, turn.stopped) == ("done", "interrupted")
    err = s.scalars(select(AssistMessageModel).where(AssistMessageModel.kind == "error")).one()
    assert err.payload_json == {"code": "interrupted", "retryable": True}


def test_fresh_active_turn_is_not_recovered(s: Session, pid: ProjectId) -> None:
    first = _start(s, pid)
    turn = s.get(AssistTurnModel, first.turn_id)
    assert turn is not None
    turn.status, turn.heartbeat_at = AssistTurnStatus.RUNNING, NOW - timedelta(seconds=30)
    s.flush()
    with pytest.raises(AssistBusyError):
        _start(s, pid, caller=BOB)


def test_cancel_sets_flag_and_checks_owner(s: Session, pid: ProjectId) -> None:
    t = _start(s, pid)
    turn = s.get(AssistTurnModel, t.turn_id)
    assert turn is not None
    turn.status, turn.started_at = AssistTurnStatus.RUNNING, NOW
    s.flush()
    kw: dict[str, Any] = {"cfg": _cfg(), "now": NOW + timedelta(seconds=1)}
    with pytest.raises(AssistAccessError):
        cancel(s, pid, t.session_id, 1, caller=BOB, **kw)
    assert cancel(s, pid, t.session_id, 1, caller=WRITER, **kw) is True
    assert cancel(s, pid, t.session_id, 1, caller=ADMIN, **kw) is True
    s.refresh(turn)
    assert turn.cancel_requested and turn.status == "running"
    _finish(s, t)
    assert cancel(s, pid, t.session_id, 1, caller=WRITER, **kw) is False


def test_cancel_queued_turn_finishes_it(s: Session, pid: ProjectId) -> None:
    t = _start(s, pid)
    kw: dict[str, Any] = {"cfg": _cfg(), "caller": WRITER}
    assert cancel(s, pid, t.session_id, 1, now=NOW + timedelta(seconds=1), **kw) is True
    turn = s.get(AssistTurnModel, t.turn_id)
    assert turn is not None
    assert (turn.status, turn.stopped, turn.cancel_requested) == ("queued", None, True)
    assert cancel(s, pid, t.session_id, 1, now=NOW + timedelta(seconds=10), **kw) is True
    s.refresh(turn)
    assert (turn.status, turn.stopped) == ("done", "cancelled")
    err = s.scalars(select(AssistMessageModel).where(AssistMessageModel.kind == "error")).one()
    assert err.payload_json == {"code": "cancelled", "retryable": False}


def test_no_events_and_no_llm_calls(
    s: Session, pid: ProjectId, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("LLM не зовётся")

    monkeypatch.setattr(gw, "adapter_from_config", boom)
    monkeypatch.setattr(gw, "chat_sync", boom)
    first = _start(s, pid)
    kinds = list(
        s.scalars(select(ActivityEventModel.kind).where(ActivityEventModel.kind.like("assist.%")))
    )
    assert kinds == ["assist.opened"]
    _finish(s, first)
    _start(s, pid, caller=BOB)
    kinds = list(
        s.scalars(select(ActivityEventModel.kind).where(ActivityEventModel.kind.like("assist.%")))
    )
    assert kinds == ["assist.opened"]
