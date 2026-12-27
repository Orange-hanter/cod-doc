"""COR-033: машина состояний истории, автошаг от checkout и покрытие без «доставлена»."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import (
    EntityKind,
    Priority,
    StoryLinkKind,
    StoryRelation,
    TaskStatus,
    TaskType,
    UserStoryStatus,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel, UserStoryModel
from cod_doc.services import checkout_service, revision_service
from cod_doc.services import story_service as stories
from cod_doc.services import task_service as tasks
from cod_doc.services.story_status_machine import STATUS_LABELS, StoryStatusError
from tests._json import as_json
from tests._roles import role
from tests._story_seed import seed_plan_with_section, seed_project

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

HUMAN = "human:test"
AGENT = "agent:coder"
S = UserStoryStatus

#: Контракт RFC 43 §8.3 — списан из задания, а не из кода.
ALLOWED = {
    "draft": {"ready", "deferred"},
    "ready": {"in_progress", "draft", "deferred"},
    "in_progress": {"in_review", "ready", "deferred"},
    "in_review": {"accepted", "in_progress"},
    "accepted": {"delivered", "in_progress"},
    "delivered": {"accepted"},
    "deferred": {"draft", "ready"},
}
NEED_REASON = {("in_review", "in_progress"), ("accepted", "in_progress"), ("delivered", "accepted")}


@pytest.fixture
def session(engine_with_schema: Engine) -> Iterator[Session]:
    with transactional(make_session_factory(engine_with_schema)) as s:
        yield s


@pytest.fixture
def pid(session: Session) -> int:
    return seed_project(session)


def _story(session: Session, pid: ProjectId, status: str, sid: str = "US-001", **kw: object) -> int:
    """История в любом состоянии: create пускает не во все, поэтому статус ставится в строку."""
    story = stories.create(
        session, project_id=pid, story_id=sid, acted_by=role(session, pid, "Owner"), narrative="n",
        priority=Priority.LOW, author=HUMAN, **kw,  # type: ignore[arg-type]
    )  # fmt: skip
    assert story.row_id is not None
    session.get_one(UserStoryModel, story.row_id).status = as_json(status)
    session.flush()
    return story.row_id


def _move(session: Session, pid: ProjectId, to: str, author: str = HUMAN, reason: str | None = None) -> str:  # fmt: skip
    return stories.update_status(
        session, project_id=pid, story_id="US-001", new_status=S(to), author=author, reason=reason
    ).status.value  # fmt: skip


def _status(session: Session, pid: ProjectId, sid: str = "US-001") -> str:
    story = stories.get(session, sid, project_id=pid)
    assert story is not None
    return story.status.value


def _task(
    session: Session,
    pid: ProjectId,
    tid: str,
    sid: str = "US-001",
    plan: tuple[int, int] | None = None,
) -> None:
    plan_id, sec_id = plan or seed_plan_with_section(session, pid)
    tasks.create(
        session, project_id=pid, plan_id=plan_id, section_id=sec_id, task_id=tid, title=tid,
        type=TaskType.FEATURE, priority=Priority.LOW, author=HUMAN, story_id=sid,
    )  # fmt: skip


def _trace(session: Session, pid: ProjectId, row_id: int) -> list[tuple[str, str, str, str]]:
    """(автор, из, в, причина) каждой ревизии статуса; столько же должно быть событий."""
    revs = [
        (r.author, d["old"], d["new"], r.reason or "")
        for r in revision_service.list_for_entity(
            session, EntityKind.STORY, row_id, project_id=pid
        )
        if (d := json.loads(r.diff))["op"] == "status"
    ]  # fmt: skip
    session.flush()  # autoflush выключен
    events = session.scalars(
        select(ActivityEventModel).where(ActivityEventModel.kind == "story.status_changed")
    ).all()
    assert len(events) == len(revs)
    return revs


# --- переходы -------------------------------------------------------------------------


@pytest.mark.parametrize("to", list(ALLOWED))
@pytest.mark.parametrize("current", list(ALLOWED))
def test_transition_matrix(session: Session, pid: ProjectId, current: str, to: str) -> None:
    row_id = _story(session, pid, current)
    if to in ALLOWED[current] or to == current:
        assert _move(session, pid, to, reason="почему") == to
        assert len(_trace(session, pid, row_id)) == (to != current)
        return
    with pytest.raises(StoryStatusError) as exc:
        _move(session, pid, to, reason="почему")
    text = str(exc.value)
    assert f"`{current}` → `{to}`" in text
    assert all(f"`{s}`" in text.split("можно в:")[1] for s in ALLOWED[current])
    assert _status(session, pid) == current
    assert _trace(session, pid, row_id) == []


@pytest.mark.parametrize(
    ("current", "to"), [(c, t) for c, targets in ALLOWED.items() for t in sorted(targets)]
)
def test_reason_only_for_returns(session: Session, pid: ProjectId, current: str, to: str) -> None:
    _story(session, pid, current)
    if (current, to) not in NEED_REASON:
        assert _move(session, pid, to) == to
        return
    for empty in (None, "", "  "):
        with pytest.raises(StoryStatusError, match="причин"):
            _move(session, pid, to, reason=empty)
    assert _move(session, pid, to, reason="оплата не проходит") == to


@pytest.mark.parametrize(
    "author",
    [
        AGENT, "mcp", "system", "routine:x", "orchestrator-run-a",
        # `actor_kind_for_author` относит их к человеку — для права принять этого мало.
        "", "cli", "claude-opus-5", "human", "human:", "human:  ", "robot:x", "Human-x:y",
    ],
)  # fmt: skip
@pytest.mark.parametrize("current", ["in_review", "delivered", "draft"])
def test_only_a_human_accepts(session: Session, pid: ProjectId, current: str, author: str) -> None:
    """Отказ по умолчанию; подсказка про `ready` видна и там, где перехода нет: так звали `accepted` раньше."""
    _story(session, pid, current)
    with pytest.raises(StoryStatusError, match=r"human:<имя>.*`ready`"):
        _move(session, pid, "accepted", author=author, reason="r")
    assert _status(session, pid) == current


def test_named_human_accepts(session: Session, pid: ProjectId) -> None:
    _story(session, pid, "in_review")
    assert _move(session, pid, "accepted", author="human:web") == "accepted"
    assert _move(session, pid, "accepted", author=AGENT) == "accepted"  # то же состояние — no-op


@pytest.mark.parametrize("status", list(S))
def test_initial_states(session: Session, pid: ProjectId, status: S) -> None:
    def create() -> S:
        return stories.create(
            session, project_id=pid, story_id="US-001", acted_by=role(session, pid, "Owner"),
            narrative="n", priority=Priority.LOW, author=HUMAN, status=status,
        ).status  # fmt: skip

    if status in (S.DRAFT, S.READY, S.DEFERRED):
        assert create() is status
        return
    with pytest.raises(StoryStatusError, match="`ready`"):
        create()
    assert stories.list_for_project(session, pid) == []


def test_every_state_has_a_label() -> None:
    assert list(STATUS_LABELS.values()) == [
        "черновик", "готова к работе", "в работе", "на приёмке", "принята", "доставлена",
        "отложена",
    ]  # fmt: skip
    assert list(STATUS_LABELS) == list(S)


# --- автошаг ----------------------------------------------------------------------------


def test_checkout_moves_ready_story_once(session: Session, pid: ProjectId) -> None:
    row_id = _story(session, pid, "ready")
    plan = seed_plan_with_section(session, pid)
    _task(session, pid, "TST-001", plan=plan)
    _task(session, pid, "TST-002", plan=plan)
    checkout_service.checkout(session, "TST-001", project_id=pid, agent=AGENT)
    expected = [(AGENT, "ready", "in_progress", "checkout TST-001")]
    assert _trace(session, pid, row_id) == expected
    # Повтор того же агента и вторая задача истории её больше не двигают.
    checkout_service.checkout(session, "TST-001", project_id=pid, agent=AGENT)
    checkout_service.checkout(session, "TST-002", project_id=pid, agent=AGENT)
    assert _trace(session, pid, row_id) == expected
    assert _status(session, pid) == "in_progress"


def test_complete_from_todo_moves_ready_story(session: Session, pid: ProjectId) -> None:
    row_id = _story(session, pid, "ready")
    _task(session, pid, "TST-001")
    tasks.complete(session, project_id=pid, task_id="TST-001", author=AGENT)
    assert _trace(session, pid, row_id) == [(AGENT, "ready", "in_progress", "checkout TST-001")]


@pytest.mark.parametrize("status", sorted(set(ALLOWED) - {"ready"}))
def test_checkout_leaves_other_states_alone(session: Session, pid: ProjectId, status: str) -> None:
    row_id = _story(session, pid, status)
    _task(session, pid, "TST-001")
    checkout_service.checkout(session, "TST-001", project_id=pid, agent=AGENT)
    assert _status(session, pid) == status
    assert _trace(session, pid, row_id) == []


def test_checkout_ignores_other_relations_and_stories(session: Session, pid: ProjectId) -> None:
    _story(session, pid, "ready")
    _story(session, pid, "ready", sid="US-002")
    _task(session, pid, "TST-001", sid="US-002")
    stories.link(
        session, project_id=pid, story_id="US-001", to_kind=StoryLinkKind.TASK, to_ref="TST-001",
        relation=StoryRelation.SPECIFIED_IN, author=HUMAN,
    )  # fmt: skip
    checkout_service.checkout(session, "TST-001", project_id=pid, agent=AGENT)
    assert (_status(session, pid), _status(session, pid, "US-002")) == ("ready", "in_progress")


# --- покрытие ------------------------------------------------------------------------------


@pytest.mark.parametrize("stored", list(S))
def test_coverage_never_invents_delivery(session: Session, pid: ProjectId, stored: S) -> None:
    """Всё закрыто и отмечено: выводится только «можно на приёмку», остальное — как хранится."""
    _story(session, pid, stored.value, acceptance=["A"])
    _task(session, pid, "TST-001")
    tasks.complete(session, project_id=pid, task_id="TST-001", author=AGENT)
    stories.set_criterion_met(
        session, project_id=pid, story_id="US-001", position=0, met=True, author=HUMAN
    )
    derived = stories.coverage(session, "US-001", project_id=pid).status.value
    assert derived == ("ready_for_review" if stored in (S.READY, S.IN_PROGRESS) else stored.value)


def test_coverage_counts_task_in_review_as_started(session: Session, pid: ProjectId) -> None:
    _story(session, pid, "ready")
    _task(session, pid, "TST-001")
    assert stories.coverage(session, "US-001", project_id=pid).status.value == "ready"
    checkout_service.checkout(session, "TST-001", project_id=pid, agent=AGENT)
    assert stories.coverage(session, "US-001", project_id=pid).status.value == "in_progress"
    tasks.update_status(
        session, project_id=pid, task_id="TST-001", new_status=TaskStatus.IN_REVIEW, author=AGENT
    )
    assert stories.coverage(session, "US-001", project_id=pid).status.value == "in_progress"
