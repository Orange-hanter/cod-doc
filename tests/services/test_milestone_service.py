"""COR-040: веха — горизонт, обязательные пункты, выведенное состояние."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select

from cod_doc.domain.entities import EntityKind, MilestoneHorizon, TaskStatus, UserStoryStatus
from cod_doc.infra.db import make_session_factory
from cod_doc.infra.models import (
    ActivityEventModel,
    MilestoneModel,
    RelationModel,
    RevisionModel,
    TaskModel,
)
from cod_doc.services import (
    event_wiring,
    milestone_service,
    queue_service,
    relation_service,
    story_service,
)
from cod_doc.services.milestone_service import MilestoneError, MilestoneNotFoundError
from tests.services.test_relation_service import W

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.engine import Engine

SECTION = "plan_section:plan#A"


@pytest.fixture
def w(engine_with_schema: Engine, tmp_path: Path) -> Iterator[W]:
    event_wiring.install()
    with make_session_factory(engine_with_schema)() as session:
        yield W(session, tmp_path)


def _create(w: W, key: str = "context", **kw: Any) -> milestone_service.MilestonePayload:
    kw = {"title": "История с контекстом", "horizon": MilestoneHorizon.NOW, "author": "t", **kw}
    return milestone_service.create(w.s, project_id=w.pid, key=key, **kw)


def _update(w: W, key: str = "context", **kw: Any) -> milestone_service.MilestonePayload:
    return milestone_service.update(w.s, project_id=w.pid, key=key, author="t", **kw)


def _read(w: W, key: str = "context") -> milestone_service.MilestonePayload:
    w.s.flush()
    return next(m for m in milestone_service.list_for_project(w.s, w.pid) if m["key"] == key)


_PATH = [
    UserStoryStatus.READY,
    UserStoryStatus.IN_PROGRESS,
    UserStoryStatus.IN_REVIEW,
    UserStoryStatus.ACCEPTED,
    UserStoryStatus.DELIVERED,
]


def _story_status(w: W, story_id: str, status: UserStoryStatus) -> None:
    """Провести историю из черновика до ``status`` разрешёнными переходами."""
    for step in _PATH[: _PATH.index(status) + 1]:
        story_service.update_status(
            w.s, project_id=w.pid, story_id=story_id, new_status=step, author="human:dakh"
        )
    w.s.flush()


def _count(w: W, model: type) -> int:
    w.s.flush()
    return w.s.scalar(select(func.count()).select_from(model)) or 0


def test_reached_when_every_required_story_is_delivered(w: W) -> None:
    out = _create(w, required=["US-007", "US-064"], optional=["US-100"])
    assert (out["done"], out["total"], out["reached"]) == (0, 2, False)
    assert [(i["ref"], i["required"]) for i in out["items"]] == [
        ("story:US-007", True),
        ("story:US-064", True),
        ("story:US-100", False),
    ]

    _story_status(w, "US-007", UserStoryStatus.DELIVERED)
    half = _read(w)
    assert (half["done"], half["reached"], half["reached_at"]) == (1, False, None)

    _story_status(w, "US-064", UserStoryStatus.DELIVERED)
    full = _read(w)
    assert full["reached"] is True  # US-100 не обязательна
    last = w.s.scalars(
        select(ActivityEventModel.ts)
        .where(ActivityEventModel.kind == "story.status_changed")
        .order_by(ActivityEventModel.ts.desc())
    ).first()
    assert last is not None and full["reached_at"] is not None
    assert datetime.fromisoformat(full["reached_at"]) == last.replace(tzinfo=UTC)


def test_accepted_is_not_delivered(w: W) -> None:
    _create(w, required=["US-007"])
    _story_status(w, "US-007", UserStoryStatus.ACCEPTED)
    assert _read(w)["reached"] is False


def test_without_required_items_a_milestone_is_never_reached(w: W) -> None:
    out = _create(w, optional=["US-007"])
    _story_status(w, "US-007", UserStoryStatus.DELIVERED)
    assert (out["reached"], _read(w)["reached"]) == (False, False)


def test_plan_section_is_done_with_its_last_open_task(w: W) -> None:
    out = _create(w, required=[SECTION])
    assert out["items"][0]["tasks"] == ["ADO-001", "ADO-002"]
    first, second = w.s.scalars(select(TaskModel).order_by(TaskModel.task_id))
    closed = datetime(2026, 12, 20, 9, tzinfo=UTC)
    first.status, first.completed_at = TaskStatus.DONE, closed
    assert _read(w)["reached"] is False

    second.status = TaskStatus.CANCELLED  # отменённая не держит и в счёт не идёт
    out = _read(w)
    assert (out["reached"], out["reached_at"]) == (True, closed.isoformat())
    assert out["items"][0]["tasks"] == ["ADO-001"]

    first.status = TaskStatus.CANCELLED  # ни одной сделанной — не результат
    assert _read(w)["reached"] is False


def test_queue_position_does_not_change_a_milestone(w: W) -> None:
    for story in ("US-007", "US-064"):
        _story_status(w, story, UserStoryStatus.READY)
    before = _create(w, required=["US-007", "US-064"])
    queue = [i.ref for i in queue_service.items(w.s, project_id=w.pid) if i.kind == "story"]
    assert set(queue) == {"US-007", "US-064"}
    queue_service.move(w.s, project_id=w.pid, kind="story", ref=queue[-1], position=1, author="t")
    w.s.flush()
    moved = [i.ref for i in queue_service.items(w.s, project_id=w.pid) if i.kind == "story"]
    assert moved != queue
    assert _read(w) == before


def test_tasks_of_a_story_come_from_links_and_relations(w: W) -> None:
    relation_service.relate(
        w.s,
        project_id=w.pid,
        from_ref="story:US-007",
        type="implemented_by",
        to_ref="task:ADO-002",
        author="t",
    )
    assert _create(w, required=["US-007"])["items"][0]["tasks"] == ["ADO-002"]


def test_update_changes_only_what_is_named(w: W) -> None:
    _create(w, description="d", required=["US-007"], optional=["US-064"])
    out = _update(w, horizon=MilestoneHorizon.LATER)
    assert (out["title"], out["description"]) == ("История с контекстом", "d")
    assert (out["horizon"], out["total"], len(out["items"])) == ("later", 1, 2)

    # Названный в одном наборе уходит из другого.
    out = _update(w, required=["US-007", "US-064"], description="")
    assert out["description"] is None
    assert [i["required"] for i in out["items"]] == [True, True]
    assert _count(w, RelationModel) == 2

    assert _update(w, required=[])["items"] == []


def test_repeating_the_same_update_leaves_no_trace(w: W) -> None:
    _create(w, required=["US-007"])
    before = _count(w, RevisionModel), _count(w, ActivityEventModel)
    _update(w, title="История с контекстом", required=["US-007"], optional=[])
    assert (_count(w, RevisionModel), _count(w, ActivityEventModel)) == before


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"key": "Веха 1"}, "ключ вехи"),
        ({"title": "  "}, "название"),
        ({"required": ["US-404", "ADO-001"]}, "US-404.*ADO-001"),
        ({"required": ["task:ADO-001"]}, "допустимы только"),
        ({"required": ["US-007"], "optional": ["story:US-007"]}, "или обязательное, или нет"),
    ],
)
def test_bad_input_writes_nothing(w: W, kw: dict[str, Any], message: str) -> None:
    with pytest.raises(MilestoneError, match=message):
        _create(w, **kw)
    assert _count(w, MilestoneModel) == 0


def test_key_is_taken_once(w: W) -> None:
    _create(w)
    with pytest.raises(MilestoneError, match="уже есть"):
        _create(w)


def test_order_is_horizon_then_creation(w: W) -> None:
    for key, horizon in (("c", "later"), ("a", "now"), ("b", "next"), ("d", "now")):
        _create(w, key, horizon=MilestoneHorizon(horizon))
    assert [m["key"] for m in milestone_service.list_for_project(w.s, w.pid)] == list("adbc")


def test_delete_takes_edges_and_leaves_stories(w: W) -> None:
    _create(w, required=["US-007"])
    milestone_service.delete(w.s, project_id=w.pid, key="context", author="t")
    assert (_count(w, MilestoneModel), _count(w, RelationModel)) == (0, 0)
    with pytest.raises(MilestoneNotFoundError):
        milestone_service.delete(w.s, project_id=w.pid, key="context", author="t")
    assert w.s.scalars(
        select(RevisionModel).where(RevisionModel.entity_kind == EntityKind.MILESTONE)
    ).all()
