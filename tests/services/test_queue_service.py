"""COR-033: единая очередь историй, планов RFC и поддержки."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import event, select

from cod_doc.domain.entities import (
    Priority,
    StoryLinkKind,
    StoryRelation,
    TaskStatus,
    TaskType,
    UserStoryStatus,
)
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    ActivityEventModel,
    DependencyModel,
    PlanModel,
    RevisionModel,
    TaskModel,
    UserStoryModel,
)
from cod_doc.services import (
    plan_service,
    queue_service,
    roadmap_service,
    story_service,
    task_service,
)
from cod_doc.services.queue_service import QueueError
from tests._roles import role
from tests.services.test_plan_stream import journal
from tests.services.test_story_sections import _seed_project

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

AUTHOR = "human:test"
S = UserStoryStatus


class World:
    """Проект с модулем ``stock``; всё пишется сервисами, как на живой поверхности."""

    def __init__(self, session: Session) -> None:
        self.s = session
        self.pid = _seed_project(session)
        self.owner = role(session, self.pid, "Owner")
        story_service.create_section(
            session, project_id=self.pid, key="stock", title="Запасы", author=AUTHOR
        )

    def plan(self, scope: str, *, tasks: int = 1) -> None:
        plan = plan_service.create_plan(
            self.s, project_id=self.pid, scope=scope, principle=None, author=AUTHOR
        )
        section = plan_service.create_section(
            self.s, project_id=self.pid, plan_scope=scope, letter="A", title="A", author=AUTHOR
        )
        for i in range(tasks):
            self.task(f"{scope}-{i}", plan_id=plan.row_id, section_id=section.row_id)

    def task(self, title: str, **kw: Any) -> str:
        kw.setdefault("priority", Priority.LOW)
        task = task_service.create(
            self.s, project_id=self.pid, title=title, type=TaskType.CHORE, author=AUTHOR, **kw
        )
        assert task.task_id is not None
        return task.task_id

    def support(self, title: str, **kw: Any) -> str:
        return self.task(title, module="stock", **kw)

    def story(self, ref: str, status: UserStoryStatus = S.READY, **kw: Any) -> None:
        kw.setdefault("priority", Priority.LOW)
        story_service.create(
            self.s, project_id=self.pid, story_id=ref, narrative=f"история {ref}",
            acted_by=self.owner, section_key="stock", author=AUTHOR, **kw,
        )  # fmt: skip
        if status is not S.DRAFT:
            self.status(ref, status)

    def status(self, ref: str, status: UserStoryStatus) -> None:
        story_service.update_status(
            self.s, project_id=self.pid, story_id=ref, new_status=status, author=AUTHOR, reason="r"
        )

    def move(self, address: str, **where: Any) -> Any:
        kind, ref = queue_service.parse_address(address)
        return queue_service.move(
            self.s, project_id=self.pid, kind=kind, ref=ref, author=AUTHOR, **where
        )

    def order(self) -> list[str]:
        return [f"{i.kind}:{i.ref}" for i in queue_service.items(self.s, project_id=self.pid)]

    def ranks(self) -> dict[str, str | None]:
        self.s.flush()
        out: dict[str, str | None] = {}
        for ref, rank in (
            (PlanModel.scope, PlanModel.rank),
            (UserStoryModel.story_id, UserStoryModel.queue_rank),
            (TaskModel.task_id, TaskModel.queue_rank),
        ):
            out |= {str(r): v for r, v in self.s.execute(select(ref, rank)).all()}
        return out

    def roadmap(self) -> list[str]:
        self.s.flush()
        queue = roadmap_service.sequence(self.s, project_id=self.pid)
        return [row.title for row in queue.rows]

    def hints(self) -> list[tuple[str, str, str]]:
        found = queue_service.transfer_hints(self.s, project_id=self.pid)
        return [(h.task, h.owner, h.waiting) for h in found]


@pytest.fixture
def w(engine_with_schema: Engine) -> Iterator[World]:
    with transactional(make_session_factory(engine_with_schema)) as s:
        yield World(s)


# --- состав и порядок -----------------------------------------------------------------


def test_three_kinds_share_one_order(w: World) -> None:
    w.plan("rfc-a")
    w.story("US-001")
    support = w.support("поддержка")
    w.plan("rfc-b")  # после историй, хотя последний план — rfc-a
    w.plan("empty", tasks=0)
    w.story("US-002", S.DRAFT)
    assert w.order() == ["plan:rfc-a", "story:US-001", f"task:{support}", "plan:rfc-b"]

    first, story, task, _ = queue_service.items(w.s, project_id=w.pid)
    assert (first.position, first.module, first.priority, first.open_tasks) == (1, None, None, 1)
    assert (story.title, story.status, story.module) == ("история US-001", "ready", "stock")
    assert (task.title, task.module, task.open_tasks, task.total_tasks) == (
        "поддержка", "stock", 1, 1,
    )  # fmt: skip


def test_first_plan_lands_after_existing_stories(w: World) -> None:
    w.story("US-001")
    w.plan("rfc-a")
    assert w.order() == ["story:US-001", "plan:rfc-a"]


def test_membership_follows_open_tasks(w: World) -> None:
    support, backlog = w.support("s"), w.support("b")
    w.plan("rfc-a")
    assert w.order() == [f"task:{support}", f"task:{backlog}", "plan:rfc-a"]
    task_service.update_status(
        w.s, project_id=w.pid, task_id=backlog, new_status=TaskStatus.BACKLOG, author=AUTHOR
    )
    plan_task = w.s.scalars(select(TaskModel.task_id).where(TaskModel.title == "rfc-a-0")).one()
    for task_id in (support, plan_task):
        task_service.complete(w.s, project_id=w.pid, task_id=task_id, author=AUTHOR)
    assert w.order() == []


def test_task_of_a_story_is_not_an_item(w: World) -> None:
    w.story("US-001")
    task_id = w.task("t", story_id="US-001")
    assert w.order() == ["story:US-001"]
    assert w.ranks()[task_id] is None


def test_blocked_means_nothing_can_be_taken(w: World) -> None:
    w.story("US-001")
    blocker = w.support("внешняя")
    w.task("ждёт", story_id="US-001", blocked_by=[blocker])

    def blocked() -> bool:
        return next(
            i.blocked for i in queue_service.items(w.s, project_id=w.pid) if i.ref == "US-001"
        )

    assert blocked()
    free = w.task("свободна", story_id="US-001")
    assert not blocked()
    task_service.complete(w.s, project_id=w.pid, task_id=free, author=AUTHOR)
    assert blocked()
    task_service.complete(w.s, project_id=w.pid, task_id=blocker, author=AUTHOR)
    assert not blocked()


# --- вход в очередь ---------------------------------------------------------------------


def test_ready_goes_to_the_tail_and_return_keeps_the_place(w: World) -> None:
    w.story("US-001")
    w.story("US-002", S.DRAFT)
    w.story("US-003")
    before = journal(w.s)
    w.status("US-002", S.READY)
    assert journal(w.s) == (before[0] + 1, before[1] + 1)  # ранг — в записи перехода
    assert w.order() == ["story:US-001", "story:US-003", "story:US-002"]
    revision = w.s.scalars(select(RevisionModel).order_by(RevisionModel.row_id.desc())).first()
    activity = w.s.scalars(
        select(ActivityEventModel).order_by(ActivityEventModel.row_id.desc())
    ).first()
    assert revision is not None and activity is not None
    assert json.loads(revision.diff)["queue_rank"] == w.ranks()["US-002"]
    assert activity.payload["queue_rank"] == w.ranks()["US-002"]

    rank = w.ranks()["US-001"]
    w.status("US-001", S.DEFERRED)
    assert w.order() == ["story:US-003", "story:US-002"]
    w.status("US-001", S.READY)
    assert w.order() == ["story:US-001", "story:US-003", "story:US-002"]
    assert w.ranks()["US-001"] == rank


def test_place_freed_for_a_while_is_not_given_to_a_new_item(w: World) -> None:
    w.story("US-001")
    w.status("US-001", S.DEFERRED)
    w.story("US-002")
    ranks = w.ranks()
    assert str(ranks["US-001"]) < str(ranks["US-002"])


def test_story_created_ready_gets_a_place(w: World) -> None:
    w.story("US-001")
    story_service.create(
        w.s, project_id=w.pid, story_id="US-002", narrative="n", acted_by=w.owner,
        priority=Priority.CRITICAL, status=S.READY, author=AUTHOR,
    )  # fmt: skip
    assert w.ranks()["US-002"] is not None
    assert w.order() == ["story:US-001", "story:US-002"]


# --- перестановка -------------------------------------------------------------------------


@pytest.fixture
def full(w: World) -> World:
    """plan:rfc-a, story:US-001, story:US-002, plan:rfc-b, task:WRK-001."""
    w.plan("rfc-a")
    w.story("US-001")
    w.story("US-002")
    w.plan("rfc-b")
    assert w.support("s") == "WRK-001"
    return w


@pytest.mark.parametrize(
    ("item", "where", "position", "entity"),
    [
        ("task:WRK-001", {"before": "story:US-001"}, 2, "task"),
        ("story:US-001", {"after": "plan:rfc-b"}, 4, "story"),
        ("plan:rfc-b", {"position": 1}, 1, "plan"),
        ("plan:rfc-a", {"position": 99}, 5, "plan"),
        ("story:US-002", {"after": "task:WRK-001"}, 5, "story"),
    ],
)
def test_move_writes_one_rank_one_revision_one_event(
    full: World, item: str, where: dict[str, Any], position: int, entity: str
) -> None:
    ranks, before, order = full.ranks(), journal(full.s), full.order()
    moved = full.move(item, **where)
    assert (f"{moved.kind}:{moved.ref}", moved.position) == (item, position)
    rest = [i for i in order if i != item]
    assert full.order() == [*rest[: position - 1], item, *rest[position - 1 :]]
    now = full.ranks()
    assert [ref for ref in now if now[ref] != ranks[ref]] == [item.partition(":")[2]]
    assert journal(full.s) == (before[0] + 1, before[1] + 1)
    last = full.s.scalars(select(RevisionModel).order_by(RevisionModel.row_id.desc())).first()
    assert last is not None
    assert (last.entity_kind, json.loads(last.diff)["op"]) == (entity, "queue_move")


@pytest.mark.parametrize(
    "where",
    [{"position": 2}, {"after": "plan:rfc-a"}, {"before": "story:US-002"}],
)
def test_move_in_place_writes_nothing(full: World, where: dict[str, Any]) -> None:
    ranks, before = full.ranks(), journal(full.s)
    assert full.move("story:US-001", **where).position == 2
    assert (full.ranks(), journal(full.s)) == (ranks, before)


@pytest.mark.parametrize(
    ("item", "where", "why"),
    [
        ("story:US-001", {}, "ровно одна цель"),
        ("story:US-001", {"before": "plan:rfc-a", "position": 1}, "ровно одна цель"),
        ("story:US-001", {"position": 0}, "с 1"),
        ("story:US-001", {"before": "story:US-001"}, "относительно себя"),
        ("story:US-001", {"before": "US-002"}, "место очереди"),
        ("story:US-404", {"position": 1}, "такого нет"),
        ("story:US-009", {"position": 1}, "`draft`"),
        ("plan:empty", {"position": 1}, "нет открытых задач"),
        ("plan:stream", {"position": 1}, "потоковый план"),
        ("task:WRK-002", {"position": 1}, "двигайте story:US-001"),
        ("story:US-001", {"after": "plan:nope"}, "такого нет"),
    ],
)
def test_refusals_name_the_reason_and_write_nothing(
    full: World, item: str, where: dict[str, Any], why: str
) -> None:
    full.plan("empty", tasks=0)
    full.story("US-009", S.DRAFT)
    assert full.task("t", story_id="US-001") == "WRK-002"
    ranks, before = full.ranks(), journal(full.s)
    with pytest.raises(QueueError, match=why):
        full.move(item, **where)
    assert (full.ranks(), journal(full.s)) == (ranks, before)


def test_task_of_a_plan_points_at_the_plan(full: World) -> None:
    task_id = full.s.scalars(select(TaskModel.task_id).where(TaskModel.title == "rfc-a-0")).one()
    with pytest.raises(QueueError, match="двигайте plan:rfc-a"):
        full.move(f"task:{task_id}", position=1)


def _set_rank(w: World, rank: str | None, *refs: str) -> None:
    for story in w.s.scalars(select(UserStoryModel).where(UserStoryModel.story_id.in_(refs))):
        story.queue_rank = rank
    w.s.flush()


def test_unranked_go_last_and_only_those_before_the_target_get_ranks(w: World) -> None:
    for ref, priority in (("US-001", "low"), ("US-002", "low"), ("US-003", "high"), ("US-004", "low")):  # fmt: skip
        w.story(ref, priority=Priority(priority))
    _set_rank(w, None, "US-002", "US-003", "US-004")
    assert w.order() == ["story:US-001", "story:US-003", "story:US-002", "story:US-004"]
    before = journal(w.s)
    w.move("story:US-001", after="story:US-003")
    assert w.order() == ["story:US-003", "story:US-001", "story:US-002", "story:US-004"]
    ranks = w.ranks()
    assert ranks["US-003"] is not None
    assert (ranks["US-002"], ranks["US-004"]) == (None, None)
    assert journal(w.s) == (before[0] + 1, before[1] + 1)


@pytest.mark.parametrize(
    ("where", "order"),
    [
        ({"after": 0}, ["a", "b", "X", "tail"]),
        ({"before": 1}, ["X", "a", "b", "tail"]),
    ],
)
def test_move_into_a_tie_lands_on_the_named_side(
    w: World, where: dict[str, int], order: list[str]
) -> None:
    """Равные ранги двух реплик: места между ними нет, соседей не переписываем."""
    for ref in ("US-001", "US-002", "US-003", "US-004"):
        w.story(ref)
    _set_rank(w, "k", "US-001", "US-002")
    _set_rank(w, "m", "US-003")
    _set_rank(w, "p", "US-004")
    a, b, *_ = w.order()
    names = {"a": a, "b": b, "X": "story:US-004", "tail": "story:US-003"}
    ranks = w.ranks()
    ((side, index),) = where.items()
    w.move("story:US-004", **{side: (a, b)[index]})
    assert w.order() == [names[n] for n in order]
    assert {r for r, v in w.ranks().items() if v != ranks[r]} == {"US-004"}


def test_plan_move_works_between_story_ranks(full: World) -> None:
    ordered = plan_service.move_plan(
        full.s, project_id=full.pid, plan_scope="rfc-b", before="rfc-a", author=AUTHOR
    )
    # План `stream` завёлся вместе с первой задачей поддержки и стоит последним.
    assert [p.scope for p in ordered] == ["rfc-b", "rfc-a", "stream"]
    assert full.order() == [
        "plan:rfc-b", "plan:rfc-a", "story:US-001", "story:US-002", "task:WRK-001",
    ]  # fmt: skip


# --- подсказки -------------------------------------------------------------------------------


def test_transfer_hint_appears_and_disappears(w: World) -> None:
    w.story("US-001")
    w.story("US-002")
    w.plan("rfc-a")
    task = w.task("нужна обеим", story_id="US-002")
    w.task("ждёт", story_id="US-001", blocked_by=[task])
    assert w.hints() == [(task, "US-002", "US-001")]
    (hint,) = queue_service.transfer_hints(w.s, project_id=w.pid)
    assert f"передать задачу {task}" in hint.text

    before = journal(w.s)
    w.hints()
    assert journal(w.s) == before
    w.move("story:US-002", before="story:US-001")
    assert w.hints() == []
    w.move("story:US-002", after="story:US-001")
    assert w.hints() == [(task, "US-002", "US-001")]
    story_service.link(
        w.s, project_id=w.pid, story_id="US-001", to_kind=StoryLinkKind.TASK, to_ref=task,
        relation=StoryRelation.IMPLEMENTED_BY, author=AUTHOR,
    )  # fmt: skip
    assert w.hints() == []


def test_hint_needs_an_open_blocker_and_a_waiting_story(w: World) -> None:
    w.story("US-001")
    w.story("US-002")
    task = w.task("t", story_id="US-002")
    support = w.support("ждёт, но не история", blocked_by=[task])
    w.move(f"task:{support}", position=1)
    assert w.hints() == []
    w.task("ждёт", story_id="US-001", blocked_by=[task])
    assert w.hints() != []
    task_service.complete(w.s, project_id=w.pid, task_id=task, author=AUTHOR)
    assert w.hints() == []


# --- дорожная карта ----------------------------------------------------------------------------


def test_roadmap_without_queued_stories_keeps_the_plan_order(w: World) -> None:
    """Порядок — литерал прежнего правила: ранг плана, секция, приоритет, task_id."""
    w.plan("rfc-a")
    w.story("US-001", S.DRAFT)
    w.task("черновик low", story_id="US-001")
    w.task("черновик high", story_id="US-001", priority=Priority.HIGH)
    w.plan("rfc-b", tasks=2)
    assert w.roadmap() == ["rfc-a-0", "черновик high", "черновик low", "rfc-b-0", "rfc-b-1"]
    plan_service.move_plan(w.s, project_id=w.pid, plan_scope="rfc-b", before="rfc-a", author=AUTHOR)
    assert w.roadmap() == ["rfc-b-0", "rfc-b-1", "rfc-a-0", "черновик high", "черновик low"]


def test_roadmap_follows_the_queue(w: World) -> None:
    w.plan("rfc-a")
    w.story("US-001")
    w.story("US-002")
    support = w.support("поддержка")
    w.task("первая", story_id="US-001")
    w.task("вторая", story_id="US-002", priority=Priority.CRITICAL)
    assert w.roadmap() == ["rfc-a-0", "первая", "вторая", "поддержка"]
    w.move("story:US-002", position=1)
    w.move(f"task:{support}", before="plan:rfc-a")
    assert w.roadmap() == ["вторая", "поддержка", "rfc-a-0", "первая"]
    rows = roadmap_service.sequence(w.s, project_id=w.pid).rows
    assert [r.queue_item for r in rows] == [
        ("story", "US-002"), ("task", support), ("plan", "rfc-a"), ("story", "US-001"),
    ]  # fmt: skip


def test_task_of_two_stories_goes_with_the_earlier_one(w: World) -> None:
    w.story("US-001")
    w.story("US-002")
    w.task("первая", story_id="US-001")
    shared = w.task("общая", story_id="US-001", priority=Priority.LOW)
    story_service.link(
        w.s, project_id=w.pid, story_id="US-002", to_kind=StoryLinkKind.TASK, to_ref=shared,
        relation=StoryRelation.IMPLEMENTED_BY, author=AUTHOR,
    )  # fmt: skip
    w.move("story:US-002", position=1)
    assert w.roadmap() == ["общая", "первая"]


# --- запросы --------------------------------------------------------------------------------


def test_query_count_does_not_grow_with_the_queue(engine_with_schema: Engine, w: World) -> None:
    def seed(n: int) -> None:
        ref = f"US-{n:03d}"
        w.story(ref)
        task = w.task(f"t{n}", story_id=ref)
        w.task(f"w{n}", story_id=ref, blocked_by=[task])
        w.support(f"s{n}")
        w.plan(f"rfc-{n}")

    def count() -> int:
        w.s.commit()
        seen: list[str] = []

        def listener(_c: Any, _cur: Any, statement: str, *_: Any) -> None:
            seen.append(statement)

        event.listen(engine_with_schema, "before_cursor_execute", listener)
        try:
            queue_service.items(w.s, project_id=w.pid)
            queue_service.transfer_hints(w.s, project_id=w.pid)
            roadmap_service.sequence(w.s, project_id=w.pid)
        finally:
            event.remove(engine_with_schema, "before_cursor_execute", listener)
        return len(seen)

    seed(1)
    small = count()
    for n in range(2, 8):
        seed(n)
    assert w.s.scalars(select(DependencyModel.row_id)).all()
    assert count() == small
