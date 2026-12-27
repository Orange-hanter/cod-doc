"""ASI-012: домен ассистента и слой доступа к строкам (store)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy.orm import Session

from cod_doc.domain import entities as e
from cod_doc.domain.entities import (
    AssistAccessLevel,
    AssistMessageKind,
    AssistMode,
    AssistRequesterRole,
    AssistSessionStatus,
    AssistStopped,
    AssistTargetKind,
    AssistTurnStatus,
    actor_kind_for_author,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.models import AssistSessionModel, AssistTurnModel, ProjectModel
from cod_doc.services.assist_service import ASSIST_AUTHOR, AssistBusyError, store

if TYPE_CHECKING:
    from enum import StrEnum

    from sqlalchemy.engine import Engine

    from cod_doc.domain.ids import ProjectId

NOW = datetime(2026, 12, 2, tzinfo=UTC)


def _project(s: Session, slug: str) -> ProjectId:
    proj = ProjectModel(slug=slug, title=slug, root_path="/tmp", config_json={})
    s.add(proj)
    s.flush()
    return proj.row_id


def _create(s: Session, pid: ProjectId, ref: str, kind: str = "adr") -> AssistSessionModel:
    return store.create_session(
        s,
        pid,
        kind=kind,
        ref=ref,
        uid=None,
        lens=kind,
        author="human:a",
        title="t",
        context=[],
        now=NOW,
    )


def _open(
    s: Session, pid: ProjectId, ref: str, kind: str, author: str = "human:a"
) -> tuple[AssistSessionModel, bool]:
    return store.get_or_create_open_session(
        s,
        pid,
        kind=kind,
        ref=ref,
        uid=None,
        lens=kind,
        author=author,
        title="t",
        context=[],
        now=NOW,
    )


def _turn(s: Session, sess: AssistSessionModel) -> AssistTurnModel:
    return store.create_turn(
        s,
        sess,
        mode="discuss",
        requested_by="human:a",
        spend_actor="human:a",
        requester_role=AssistRequesterRole.WRITER,
        protocol="tools",
        model=None,
        lite_model=None,
        now=NOW,
    )


def test_session_ids_are_sequential_per_project(engine_with_schema: Engine) -> None:
    with Session(engine_with_schema) as s:
        p1, p2 = _project(s, "one"), _project(s, "two")
        ids = [_create(s, p1, f"ADR-{i}").session_id for i in range(3)]
        assert ids == ["AS-001", "AS-002", "AS-003"]
        assert _create(s, p2, "ADR-1").session_id == "AS-001"


def test_get_or_create_returns_existing_open_session(
    engine_with_schema: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(engine_with_schema) as s:
        pid = _project(s, "p")
        first, created = _open(s, pid, "Q-001", "question")
        again, created_again = _open(s, pid, "Q-001", "question")
        assert created is True
        assert (again, created_again) == (first, False)

        # гонка: между SELECT и INSERT другой писатель вставил открытую сессию
        real = store.open_session_for
        calls: list[int] = []

        def racing(
            session: Session, project_id: ProjectId, kind: str, ref: str
        ) -> AssistSessionModel | None:
            calls.append(1)
            if len(calls) == 1:
                _create(session, project_id, "ADR-9")
                return None
            return real(session, project_id, kind, ref)

        monkeypatch.setattr(store, "open_session_for", racing)
        winner, created_race = _open(s, pid, "ADR-9", "adr")
        assert created_race is False
        assert winner.target_ref == "ADR-9"
        # внешняя транзакция цела: после вызова в ней пишется другая строка
        assert _create(s, pid, "ADR-10").session_id == "AS-003"
        s.flush()


def test_project_kind_session_per_author(engine_with_schema: Engine) -> None:
    """ASI-076: уникального индекса у project нет — открытая сессия своя у каждого автора."""
    with Session(engine_with_schema) as s:
        pid = _project(s, "p")
        a, ca = _open(s, pid, "", "project")
        b, cb = _open(s, pid, "", "project", author="human:b")
        again, c_again = _open(s, pid, "", "project")
        assert (ca, cb, c_again) == (True, True, False)
        assert a is not b and again is a


def test_turn_busy_and_numbering(engine_with_schema: Engine) -> None:
    with Session(engine_with_schema) as s:
        sess = _create(s, _project(s, "p"), "ADR-1")
        first = _turn(s, sess)
        with pytest.raises(AssistBusyError) as raised:
            _turn(s, sess)
        assert (raised.value.turn_no, raised.value.requested_by) == (1, "human:a")
        first.status = AssistTurnStatus.DONE
        s.flush()
        assert _turn(s, sess).turn_no == 2
        assert store.active_turn(s, sess) is not None


def test_append_message_assigns_seq(engine_with_schema: Engine) -> None:
    with Session(engine_with_schema) as s:
        sess = _create(s, _project(s, "p"), "ADR-1")
        turn = _turn(s, sess)
        for i in (1, 2):
            m = store.append_message(
                s, sess, turn=turn, role="user", kind="text", author="human:a", body="x", now=NOW
            )
            assert m.seq == i
        with pytest.raises(ValueError):
            store.append_message(
                s, sess, turn=None, role="user", kind="bogus", author="a", body="x", now=NOW
            )
        store.append_message(
            s,
            sess,
            turn=None,
            role="agent",
            kind="summary",
            author=ASSIST_AUTHOR,
            body="s",
            now=NOW,
        )
        assert [m.seq for m in store.messages(s, sess, after_seq=1)] == [2, 3]
        assert [m.seq for m in store.messages(s, sess, kinds={"summary"})] == [3]
        assert store.to_message(store.messages(s, sess)[0]).kind is AssistMessageKind.TEXT
        assert store.to_session(sess).status is AssistSessionStatus.OPEN
        assert store.to_turn(turn).mode is AssistMode.DISCUSS


def _values(enum: type[StrEnum]) -> set[str]:
    return {m.value for m in enum}


def test_domain_enums_match_schema_comments() -> None:
    assert _values(AssistTargetKind) == {
        "question", "adr", "document", "section", "task", "plan", "story",
        "finding", "curator_item", "revision", "project",
    }  # fmt: skip
    assert _values(AssistSessionStatus) == {"open", "closed", "abandoned"}
    assert _values(AssistTurnStatus) == {"queued", "running", "done"}
    assert _values(AssistStopped) == {
        "answered", "clarify", "max_steps", "budget", "error", "cancelled", "interrupted",
    }  # fmt: skip
    assert _values(AssistMode) == {"discuss", "generate", "check"}
    assert _values(e.AssistMessageRole) == {"user", "agent", "tool"}
    assert _values(AssistMessageKind) == {
        "text", "reply", "clarify", "evidence", "proposal", "remark", "step", "error", "summary",
    }  # fmt: skip
    assert [m.value for m in AssistAccessLevel] == ["off", "read", "draft"]
    assert actor_kind_for_author(ASSIST_AUTHOR).value == "agent"
