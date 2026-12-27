"""ASI-026: sweep — закрытие простоя, сроки хранения, восстановление ходов (RFC 37 §12.5)."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, text

import tests.services.test_assist_turn_start as base
from cod_doc.domain.entities import AssistRequesterRole, AssistSessionStatus
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.models import AssistMessageModel, AssistSessionModel, AssistTurnModel
from cod_doc.services import search_service
from cod_doc.services.assist_service import store
from cod_doc.services.assist_service.sessions import SweepResult, sweep
from tests._json import as_json
from tests.services.test_assist_turn_start import NOW, _cfg

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

factory, pid, s = base.factory, base.pid, base.s
DAY = timedelta(days=1)
EVIDENCE = [
    {"id": "E1", "kind": "question", "ref": "question:Q-001", "revision": "r1", "tokens": 9}
]


def _session(
    s: Session,
    pid: ProjectId,
    ref: str,
    *,
    status: str = "open",
    lens: str = "question",
    kind: str = "question",
    updated: Any = None,
    closed: Any = None,
    summary: str | None = None,
) -> AssistSessionModel:
    row = store.create_session(
        s, pid, kind=kind, ref=ref, uid=None, lens=lens, author="human:alice", title=ref,
        context=[], now=updated or NOW,
    )  # fmt: skip
    row.status, row.closed_at, row.summary = AssistSessionStatus(status), closed, summary
    s.flush()
    return row


def _turn(s: Session, row: AssistSessionModel, status: str, stopped: str | None) -> AssistTurnModel:
    t = store.create_turn(
        s, row, mode="discuss", requested_by="human:alice", spend_actor="human:alice", requester_role=AssistRequesterRole.WRITER,
        protocol="json", model="m", lite_model="m", now=NOW,
    )  # fmt: skip
    t.status, t.stopped = as_json((status, stopped))
    s.flush()
    return t


def _msg(s: Session, row: AssistSessionModel, kind: str, payload: Any = None) -> None:
    store.append_message(
        s, row, turn=None, role="agent", kind=kind, author="agent:assist", body=kind,
        payload=payload, now=row.updated_at,
    )  # fmt: skip


def _run(s: Session, pid: ProjectId) -> SweepResult:
    return sweep(s, pid, cfg=_cfg(), now=NOW)


def test_idle_sessions_are_closed_or_abandoned(s: Session, pid: ProjectId) -> None:
    old = NOW - timedelta(hours=25)
    done = _session(s, pid, "Q-001", updated=old)
    _turn(s, done, "done", "answered")
    empty = _session(s, pid, "Q-002", updated=old)
    busy = _session(s, pid, "Q-003", updated=old)
    _turn(s, busy, "queued", None)
    fresh = _session(s, pid, "Q-004", updated=NOW - timedelta(hours=1))
    assert _run(s, pid) == SweepResult(closed=1, abandoned=1)
    assert (done.status, done.closed_at) == ("closed", NOW)
    assert done.summary is not None
    assert "Ходов: 1 (answered: 1)" in done.summary
    assert (empty.status, empty.closed_at, empty.summary) == ("abandoned", NOW, None)
    assert (busy.status, fresh.status) == ("open", "open")
    assert search_service.search(s, project_id=pid, query="Ходов", scope="assist")["total"] == 1


@pytest.mark.parametrize(
    ("status", "lens", "age_days", "deleted"),
    [
        ("abandoned", "question", 8, True),
        ("abandoned", "question", 6, False),
        ("closed", "project", 91, True),
        ("closed", "project", 89, False),
        ("closed", "question", 91, False),
        ("closed", "question", 31, False),
        ("closed", "question", 29, False),
    ],
)
def test_retention_rules(
    s: Session, pid: ProjectId, status: str, lens: str, age_days: int, deleted: bool
) -> None:
    kind = "project" if lens == "project" else "question"
    row = _session(
        s, pid, "p" if kind == "project" else "Q-001", status=status, lens=lens, kind=kind,
        closed=NOW - age_days * DAY, summary="итог" if status == "closed" else None,
        updated=NOW - age_days * DAY,
    )  # fmt: skip
    session_id = row.session_id
    for k in ("text", "clarify", "proposal", "summary", "step"):
        _msg(s, row, k)
    _msg(s, row, "evidence", EVIDENCE)
    search_service.index_assist_session(s, row)
    result = _run(s, pid)
    kept = s.scalars(
        select(AssistSessionModel).where(AssistSessionModel.row_id == row.row_id)
    ).all()
    assert (not kept) is deleted
    assert result.deleted_sessions == int(deleted)
    indexed = s.execute(text("SELECT count(*) FROM db_search_idx WHERE kind = 'assist'")).scalar()
    assert indexed == (1 if status == "closed" and not deleted else 0)
    if deleted:
        assert s.scalars(select(AssistMessageModel)).all() == []  # каскад
        assert session_id
        return
    kinds = {m.kind for m in s.scalars(select(AssistMessageModel))}
    trimmed = status == "closed" and age_days > 30
    assert ("step" not in kinds) is trimmed
    assert {"text", "clarify", "proposal", "summary"} <= kinds
    evidence = s.scalars(
        select(AssistMessageModel).where(AssistMessageModel.kind == "evidence")
    ).one()
    want = [{"id": "E1", "ref": "question:Q-001", "revision": "r1"}] if trimmed else EVIDENCE
    assert evidence.payload_json == want
    assert (result.deleted_steps, result.trimmed_evidence) == ((1, 1) if trimmed else (0, 0))


def test_sweep_recovers_interrupted_turns(s: Session, pid: ProjectId) -> None:
    row = _session(s, pid, "Q-001", updated=NOW - timedelta(minutes=10))
    turn = _turn(s, row, "running", None)
    turn.created_at = turn.started_at = NOW - timedelta(minutes=10)
    s.flush()
    assert _run(s, pid) == SweepResult(interrupted=1)
    assert (turn.status, turn.stopped) == ("done", "interrupted")


def test_sweep_result_counts(s: Session, pid: ProjectId) -> None:
    old = NOW - timedelta(hours=25)
    _turn(s, _session(s, pid, "Q-001", updated=old), "done", "clarify")
    _session(s, pid, "Q-002", updated=old)
    _session(s, pid, "Q-003", status="abandoned", closed=NOW - 8 * DAY, updated=NOW - 8 * DAY)
    done = _session(s, pid, "Q-004", status="closed", closed=NOW - 40 * DAY, summary="итог")
    _msg(s, done, "step")
    _msg(s, done, "evidence", EVIDENCE)
    stuck = _session(s, pid, "Q-005", updated=NOW - timedelta(minutes=10))
    t = _turn(s, stuck, "running", None)
    t.created_at = NOW - timedelta(minutes=10)
    s.flush()
    assert _run(s, pid) == SweepResult(1, 1, 1, 1, 1, 1)
    assert _run(s, pid) == SweepResult()
