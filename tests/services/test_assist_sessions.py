"""ASI-025: open, get, list, context_set, close и итог сессии (RFC 37 §13.3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

import tests.services.test_assist_turn_start as base
from cod_doc.config import Config
from cod_doc.domain.entities import AssistAccessLevel, AssistMode, AssistTurnStatus
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import transactional
from cod_doc.infra.models import ActivityEventModel, AssistMessageModel, AssistTurnModel
from cod_doc.services import adr_service, llm_spend, request_identity
from cod_doc.services.assist_service import (
    AssistAccessError,
    AssistBusyError,
    AssistDisabledError,
    AssistPrivacyError,
    AssistSessionClosedError,
    AssistTargetError,
    TargetRef,
    close,
    context_set,
    get,
    list_sessions,
    sessions,
    store,
    summarize,
    turn_start,
)
from cod_doc.services.assist_service.policy import Caller
from cod_doc.services.request_identity import Identity
from tests._json import as_json
from tests._scripted_adapter import ScriptedAdapter, raise_status, text
from tests.services.test_assist_turn_start import (
    NOW,
    Q1,
    WRITER,
    _cfg,
)

factory, pid, s = base.factory, base.pid, base.s

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

Q2 = TargetRef("question", "Q-002")
READER = Caller("human:rita", "reader", frozenset({"rita"}))
CAROL = Caller("human:carol", "writer", frozenset({"carol"}))


def _events(s: Session, kind: str) -> list[ActivityEventModel]:
    return list(s.scalars(select(ActivityEventModel).where(ActivityEventModel.kind == kind)))


def _turn(s: Session, pid: ProjectId, target: TargetRef = Q1, who: Caller = WRITER) -> None:
    turn_start(
        s, pid, text="Что решено?", mode=AssistMode.DISCUSS, caller=who, target=target,
        cfg=_cfg(), now=NOW,
    )  # fmt: skip


def _finish(s: Session, stopped: str = "answered") -> None:
    for t in s.scalars(select(AssistTurnModel)):
        t.status, t.stopped, t.finished_at = AssistTurnStatus.DONE, as_json(stopped), NOW
    s.flush()


def _open(s: Session, pid: ProjectId, target: TargetRef = Q1, who: Caller = WRITER) -> None:
    sessions.open(s, pid, target=target, caller=who, cfg=_cfg(), now=NOW)


def test_open_is_get_or_create(s: Session, pid: ProjectId) -> None:
    first = sessions.open(s, pid, target=Q1, caller=WRITER, cfg=_cfg(), now=NOW)
    second = sessions.open(s, pid, target=Q1, caller=WRITER, cfg=_cfg(), now=NOW)
    assert (first.session_id, second.session_id) == ("AS-001", "AS-001")
    assert (first.title, first.status.value) == ("Q-001", "open")
    events = _events(s, "assist.opened")
    assert len(events) == 1
    assert events[0].payload["session_id"] == "AS-001"


def test_open_checks_access_and_privacy(s: Session, pid: ProjectId) -> None:
    with pytest.raises(AssistAccessError):
        _open(s, pid, Q2, READER)
    with pytest.raises(AssistPrivacyError):
        _open(s, pid, TargetRef("document", "secret/x"))
    with pytest.raises(AssistTargetError):
        _open(s, pid, TargetRef("question", "Q-404"))
    assert list_sessions(s, pid, caller=WRITER, cfg=_cfg()) == []


def test_first_turn_replaces_title_of_opened_session(s: Session, pid: ProjectId) -> None:
    _open(s, pid)
    _turn(s, pid)
    assert store.session_by_id(s, pid, "AS-001").title == "Что решено?"  # type: ignore[union-attr]


def test_get_returns_view_after_seq(s: Session, pid: ProjectId) -> None:
    _turn(s, pid)
    row = store.session_by_id(s, pid, "AS-001")
    assert row is not None
    for kind in ("step", "reply", "clarify", "evidence"):
        store.append_message(
            s, row, turn=None, role="agent", kind=kind, author="agent:assist", body=kind, now=NOW
        )
    assert [
        m.seq for m in get(s, pid, "AS-001", caller=WRITER, cfg=_cfg(), after_seq=3).messages
    ] == [4, 5]  # step (2) скрыт
    assert [m.kind.value for m in get(s, pid, "AS-001", caller=WRITER, cfg=_cfg()).messages] == [
        "text", "reply", "clarify", "evidence",
    ]  # fmt: skip
    assert len(get(s, pid, "AS-001", caller=WRITER, cfg=_cfg(), include_steps=True).messages) == 5
    view = get(s, pid, "AS-001", caller=WRITER, cfg=_cfg())
    assert view.active_turn is not None
    assert view.active_turn.status.value == "queued"
    assert [(c.ref, c.source) for c in view.context] == [("question:Q-001", "target")]
    assert view.pending_proposals == ()
    _finish(s)
    assert get(s, pid, "AS-001", caller=WRITER, cfg=_cfg()).active_turn is None
    with pytest.raises(AssistTargetError):
        get(s, pid, "AS-404", caller=WRITER, cfg=_cfg())


def test_list_filters(s: Session, pid: ProjectId) -> None:
    _turn(s, pid, Q1)
    _finish(s)
    _turn(s, pid, Q2, CAROL)
    row = store.session_by_id(s, pid, "AS-001")
    assert row is not None
    row.updated_at = NOW - timedelta(days=1)
    s.flush()
    assert [x.session_id for x in list_sessions(s, pid, caller=WRITER, cfg=_cfg())] == [
        "AS-002",
        "AS-001",
    ]
    assert [x.session_id for x in list_sessions(s, pid, caller=WRITER, cfg=_cfg(), target=Q1)] == [
        "AS-001"
    ]
    assert [
        x.session_id for x in list_sessions(s, pid, caller=WRITER, cfg=_cfg(), author="human:carol")
    ] == ["AS-002"]
    assert list_sessions(s, pid, caller=WRITER, cfg=_cfg(), status="closed") == []
    assert [x.session_id for x in list_sessions(s, pid, caller=WRITER, cfg=_cfg(), limit=1)] == [
        "AS-002"
    ]
    assert list_sessions(s, ProjectId(pid + 1), caller=WRITER, cfg=_cfg()) == []  # чужой проект


def test_context_set_add_and_remove(
    s: Session, pid: ProjectId, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in (1, 2):
        adr_service.create(s, project_id=pid, title="T", author="human:alice", adr_id=f"ADR-00{n}")
    _open(s, pid)
    row = store.session_by_id(s, pid, "AS-001")
    assert row is not None
    row.context_json = [
        *row.context_json,
        {"ref": "adr:ADR-001", "source": "lens", "by": "agent:assist", "excluded": False},
    ]
    s.flush()
    kw: dict[str, Any] = {"caller": WRITER, "cfg": _cfg()}
    chips = context_set(s, pid, "AS-001", add=["adr:ADR-002"], **kw)
    attached = next(c for c in chips if c.ref == "adr:ADR-002")
    assert (attached.source, attached.by, attached.excluded) == ("attached", "human:alice", False)
    assert len(context_set(s, pid, "AS-001", add=["adr:ADR-002"], **kw)) == len(chips)
    chips = context_set(s, pid, "AS-001", remove=["adr:ADR-002", "adr:ADR-001"], **kw)
    assert [(c.ref, c.excluded) for c in chips] == [
        ("question:Q-001", False),
        ("adr:ADR-001", True),
    ]
    chips = context_set(s, pid, "AS-001", add=["adr:ADR-001"], **kw)
    assert chips[1].excluded is False  # снятый чип линзы возвращается
    with pytest.raises(ValueError, match="предмет"):
        context_set(s, pid, "AS-001", remove=["question:Q-001"], **kw)
    with pytest.raises(AssistTargetError):
        context_set(s, pid, "AS-001", add=["adr:ADR-404"], **kw)
    with pytest.raises(AssistTargetError):
        context_set(s, pid, "AS-001", add=["вздор"], **kw)
    with pytest.raises(AssistPrivacyError):
        context_set(s, pid, "AS-001", add=["document:secret/x"], **kw)
    monkeypatch.setattr(sessions, "MAX_ATTACHED", 0)
    with pytest.raises(ValueError, match="не больше"):
        context_set(s, pid, "AS-001", add=["question:Q-002"], **kw)


def test_context_set_denied_during_foreign_turn(s: Session, pid: ProjectId) -> None:
    _turn(s, pid)  # ход alice
    with pytest.raises(AssistAccessError):
        context_set(s, pid, "AS-001", caller=READER, cfg=_cfg(), add=["question:Q-002"])
    store.session_by_id(s, pid, "AS-001").status = "closed"  # type: ignore[union-attr]
    with pytest.raises(AssistSessionClosedError):
        context_set(s, pid, "AS-001", caller=WRITER, cfg=_cfg(), add=["question:Q-002"])


def test_close_writes_summary_and_event(s: Session, pid: ProjectId) -> None:
    _turn(s, pid)
    _finish(s)
    closed = close(s, pid, "AS-001", caller=WRITER, cfg=_cfg(), summary="Решено: KMS", now=NOW)
    assert (closed.status.value, closed.closed_at, closed.summary) == ("closed", NOW, "Решено: KMS")
    last = s.scalars(select(AssistMessageModel).order_by(AssistMessageModel.seq.desc())).first()
    assert last is not None
    assert (last.kind, last.role, last.turn_id, last.body) == (
        "summary",
        "agent",
        None,
        "Решено: KMS",
    )
    (event,) = _events(s, "assist.closed")
    assert event.payload == {
        "session_id": "AS-001", "closed_by": "human:alice", "applied": 0, "denied": 0,
    }  # fmt: skip
    with pytest.raises(AssistSessionClosedError):
        close(s, pid, "AS-001", caller=WRITER, cfg=_cfg())


def test_close_without_summary_is_deterministic(
    s: Session, pid: ProjectId, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("LLM не зовётся")

    monkeypatch.setattr(sessions, "gateway_chat", boom)
    _turn(s, pid)
    _finish(s, "clarify")
    closed = close(s, pid, "AS-001", caller=WRITER, cfg=_cfg(), now=NOW)
    assert closed.summary == (
        "Что решено?. Ходов: 1 (clarify: 1). Предложений: принято 0, отклонено 0."
    )


def test_close_refused_during_active_turn(s: Session, pid: ProjectId) -> None:
    _turn(s, pid)
    with pytest.raises(AssistBusyError):
        close(s, pid, "AS-001", caller=WRITER, cfg=_cfg())
    assert store.session_by_id(s, pid, "AS-001").status == "open"  # type: ignore[union-attr]


def _seed_thread(factory: sessionmaker[Session], pid: ProjectId) -> None:
    with transactional(factory) as s:
        _turn(s, pid)
        _finish(s)


async def test_summarize_uses_lite_model_and_falls_back(
    factory: sessionmaker[Session],
    pid: ProjectId,
) -> None:
    _seed_thread(factory, pid)
    cfg = Config(api_key="k", lite_model="lite-x")
    adapter = ScriptedAdapter([text("Итог сессии.", usage=(120, 30))])
    assert (
        await summarize(factory, pid, "AS-001", caller=WRITER, adapter=adapter, cfg=cfg)
        == "Итог сессии."
    )
    assert adapter.calls[0]["model"] == "lite-x"
    assert "Что решено?" in adapter.calls[0]["messages"][-1]["content"]
    with transactional(factory) as s:
        used = llm_spend.usage(s, pid, bucket="assist", actor="human:alice")
        assert (used.calls, used.tokens_in, used.tokens_out) == (1, 120, 30)
    failing = ScriptedAdapter([raise_status(400)])
    assert await summarize(factory, pid, "AS-001", caller=WRITER, adapter=failing, cfg=cfg) is None


async def test_summarize_none_when_budget_exhausted(
    factory: sessionmaker[Session],
    pid: ProjectId,
) -> None:
    _seed_thread(factory, pid)
    cfg = Config(api_key="k")
    with transactional(factory) as s:
        llm_spend.record(
            s, pid, bucket="assist", actor="human:alice",
            tokens_in=cfg.assist.budget.tokens_per_member_day, tokens_out=0,
            now=datetime.now(UTC),
        )  # fmt: skip
    adapter = ScriptedAdapter([text("не должно вызываться")])
    assert await summarize(factory, pid, "AS-001", caller=WRITER, adapter=adapter, cfg=cfg) is None
    assert adapter.calls == []


def _off(s: Session, pid: ProjectId) -> None:
    store.upsert_policy(
        s, pid, values={"access_level": AssistAccessLevel.OFF}, changed_by="human:op", now=NOW
    )


def test_every_entry_point_is_closed_when_assistant_is_off(s: Session, pid: ProjectId) -> None:
    _open(s, pid)
    _off(s, pid)
    kw: dict[str, Any] = {"caller": WRITER, "cfg": _cfg()}
    for call in (
        lambda: get(s, pid, "AS-001", **kw),
        lambda: list_sessions(s, pid, **kw),
        lambda: sessions.open(s, pid, target=Q1, **kw),
        lambda: context_set(s, pid, "AS-001", add=["question:Q-002"], **kw),
        lambda: close(s, pid, "AS-001", **kw),
    ):
        with pytest.raises(AssistDisabledError):
            call()


async def test_summarize_checks_access(factory: sessionmaker[Session], pid: ProjectId) -> None:
    _seed_thread(factory, pid)
    adapter = ScriptedAdapter([text("итог")])
    cfg = Config(api_key="k")
    with pytest.raises(AssistAccessError):  # reader не вправе закрывать чужую сессию
        await summarize(factory, pid, "AS-001", caller=READER, adapter=adapter, cfg=cfg)
    with transactional(factory) as s:
        _off(s, pid)
    with pytest.raises(AssistDisabledError):
        await summarize(factory, pid, "AS-001", caller=WRITER, adapter=adapter, cfg=cfg)
    assert adapter.calls == []


def test_token_without_project_role_is_denied(s: Session, pid: ProjectId) -> None:
    _open(s, pid)
    identity = Identity(
        actor_uid="uid-x", handle="x", kind="human", token_label="t", authors={"x": "human"},
        roles={},
    )  # fmt: skip
    stray = Caller("human:x", None, frozenset({"x"}))  # токен есть, роли в проекте нет
    with request_identity.bind(identity):
        with pytest.raises(AssistAccessError):
            get(s, pid, "AS-001", caller=stray, cfg=_cfg())
        with pytest.raises(AssistAccessError):
            list_sessions(s, pid, caller=stray, cfg=_cfg())


def test_session_of_another_project_is_not_visible(s: Session, pid: ProjectId) -> None:
    _open(s, pid)
    with pytest.raises(AssistTargetError):
        get(s, ProjectId(pid + 1), "AS-001", caller=WRITER, cfg=_cfg())
