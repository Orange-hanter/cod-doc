"""COR-043: готовую работу проекта агент берёт с верха единой очереди.

Ожидаемые порядки — литералы из сида. Срочная задача стоит низко намеренно:
приоритет место в очереди не обгоняет.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from mcp.server.fastmcp import FastMCP
from sqlalchemy import event, select

from cod_doc.domain.entities import Priority, TaskStatus
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import DependencyModel, TaskModel
from cod_doc.mcp.tools import task_tools
from cod_doc.services import agent_service, checkout_service, plan_service, roadmap_service
from cod_doc.services.ready_service import ready_batch_for_project
from tests.services.test_queue_service import AUTHOR, World

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from sqlalchemy.engine import Engine

FOREIGN = ["/elsewhere/a.py"]


@pytest.fixture
def w(engine_with_schema: Engine) -> Iterator[World]:
    with transactional(make_session_factory(engine_with_schema)) as s:
        yield World(s)


@pytest.fixture
def next_ready(
    w: World, engine_with_schema: Engine, monkeypatch: pytest.MonkeyPatch
) -> Callable[[], str]:
    """Заголовок задачи, которую отдаёт ``task_next_ready``."""
    factory = make_session_factory(engine_with_schema)
    monkeypatch.setattr(task_tools, "session_factory", lambda _project: (factory, None))
    mcp = FastMCP("test")
    task_tools.register(mcp)

    def call() -> str:
        w.s.commit()
        return str(mcp._tool_manager._tools["task_next_ready"].fn(project="p")["title"])

    return call


def _pick(w: World, agent: str, **kw: Any) -> str:
    card = agent_service.pick(w.s, project_id=w.pid, agent_id=agent, **kw)
    assert card["task"] is not None, card
    return str(card["task"]["title"])


def _ready(w: World, **kw: Any) -> list[str]:
    w.s.flush()
    return [t.title for t in ready_batch_for_project(w.s, w.pid, **kw).tasks]


def _blocks(w: World, blocker: str, blocked: str) -> None:
    """Ребро напрямую: сервис цикл не пропустит."""
    w.s.flush()
    rows = dict(w.s.execute(select(TaskModel.title, TaskModel.row_id)).tuples().all())
    w.s.add(DependencyModel(from_task_id=rows[blocked], to_task_id=rows[blocker], kind="blocks"))
    w.s.flush()


def test_queue_move_changes_what_agents_take(w: World, next_ready: Callable[[], str]) -> None:
    w.plan("rfc-a")
    w.story("US-001")
    w.task("срочная", story_id="US-001", priority=Priority.CRITICAL)
    support = w.support("поддержка")
    assert next_ready() == "rfc-a-0"
    assert _pick(w, "agent:a") == "rfc-a-0"

    w.move(f"task:{support}", position=1)
    assert next_ready() == "поддержка"
    assert _pick(w, "agent:b") == "поддержка"
    assert next_ready() == "срочная"


def test_blocker_of_a_higher_place_is_lifted(w: World, next_ready: Callable[[], str]) -> None:
    w.plan("rfc-a")
    w.story("US-001")
    w.task("срочная", story_id="US-001", priority=Priority.CRITICAL)
    w.support("блокер")
    _blocks(w, "блокер", "rfc-a-0")
    assert _ready(w) == ["блокер", "срочная"]
    assert next_ready() == "блокер"
    assert _pick(w, "agent:a") == "блокер"


def test_without_stories_order_is_the_roadmap_order(w: World) -> None:
    w.plan("rfc-b", tasks=2)
    w.plan("rfc-a", tasks=0)
    plan = plan_service.get_by_scope(w.s, "rfc-a", project_id=w.pid)
    assert plan is not None and plan.row_id is not None
    tail = plan_service.create_section(
        w.s, project_id=w.pid, plan_scope="rfc-a", letter="B", title="B", author=AUTHOR
    )
    head = plan_service.list_sections(w.s, plan.row_id, project_id=w.pid)[0]
    w.task("B срочная", plan_id=plan.row_id, section_id=tail.row_id, priority=Priority.CRITICAL)
    w.task("A низкая", plan_id=plan.row_id, section_id=head.row_id)
    w.task("A высокая", plan_id=plan.row_id, section_id=head.row_id, priority=Priority.HIGH)
    expected = ["rfc-b-0", "rfc-b-1", "A высокая", "A низкая", "B срочная"]
    assert w.roadmap() == expected
    assert _ready(w) == expected
    # Выборка одного плана очередь не читает: приоритет, затем task_id.
    in_plan = plan_service.ready(w.s, plan.row_id, project_id=w.pid)
    assert [t.title for t in in_plan] == ["B срочная", "A высокая", "A низкая"]
    assert _pick(w, "agent:a", plan_scope="rfc-a") == "A высокая"


def test_top_place_without_ready_tasks_is_skipped(w: World, next_ready: Callable[[], str]) -> None:
    w.story("US-001")  # задач нет
    w.plan("rfc-a")
    w.plan("rfc-b")
    w.support("срочная", priority=Priority.CRITICAL)
    w.s.scalars(select(TaskModel).where(TaskModel.title == "rfc-a-0")).one().blocked_reason = "ждём"
    w.s.flush()
    assert _ready(w) == ["rfc-b-0", "срочная"]
    assert next_ready() == "rfc-b-0"


def test_cycle_falls_back_to_the_queue_without_lifting(
    w: World, next_ready: Callable[[], str]
) -> None:
    w.plan("rfc-a", tasks=2)
    w.plan("rfc-b")
    w.support("срочная", priority=Priority.CRITICAL)
    w.support("блокер")
    w.plan("cycle", tasks=2)
    _blocks(w, "блокер", "rfc-a-0")
    _blocks(w, "cycle-0", "cycle-1")
    assert _ready(w) == ["блокер", "rfc-a-1", "rfc-b-0", "срочная", "cycle-0"]
    _blocks(w, "cycle-1", "cycle-0")
    with pytest.raises(roadmap_service.RoadmapCycleError):
        w.roadmap()
    assert _ready(w) == ["rfc-a-1", "rfc-b-0", "срочная", "блокер"]
    assert next_ready() == "rfc-a-1"
    assert _pick(w, "agent:a") == "rfc-a-1"


def test_limit_applies_after_ordering(w: World) -> None:
    w.support("чужая", affected_files=FOREIGN)
    w.plan("rfc-a", tasks=2)
    w.support("срочная", priority=Priority.CRITICAL)
    assert _ready(w, limit=2) == ["rfc-a-0", "rfc-a-1"]
    assert _ready(w, limit=2, local_only=False) == ["чужая", "rfc-a-0"]
    assert ready_batch_for_project(w.s, w.pid, limit=1).skipped_foreign == 1
    assert ready_batch_for_project(w.s, w.pid, limit=1, local_only=False).skipped_foreign == 0


def test_foreign_and_locked_tasks_are_skipped(w: World, next_ready: Callable[[], str]) -> None:
    w.support("чужая", affected_files=FOREIGN)
    locked = w.support("занятая")
    w.plan("rfc-a")
    w.support("срочная", priority=Priority.CRITICAL)
    checkout_service.checkout(w.s, locked, project_id=w.pid, agent="agent:x")
    # Замок на todo-задаче: статус сбросили мимо release.
    w.s.scalars(select(TaskModel).where(TaskModel.task_id == locked)).one().status = TaskStatus.TODO
    w.s.flush()
    assert next_ready() == "rfc-a-0"
    assert _pick(w, "agent:a") == "rfc-a-0"


def test_query_count_does_not_grow(engine_with_schema: Engine, w: World) -> None:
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
            # Свежая сессия: строки из identity map запросов не дают.
            with transactional(make_session_factory(engine_with_schema)) as s:
                ready_batch_for_project(s, w.pid)
        finally:
            event.remove(engine_with_schema, "before_cursor_execute", listener)
        return len(seen)

    seed(1)
    small = count()
    for n in range(2, 8):
        seed(n)
    assert count() == small
