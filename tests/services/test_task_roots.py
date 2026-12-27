"""COR-032: корень задачи — секция плана, история или модуль; задачи потока следуют за историей."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import Priority, StoryLinkKind, StoryRelation, TaskType
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.models import ActivityEventModel, PlanModel, RevisionModel, TaskModel
from cod_doc.services import context_service, plan_service, story_service, task_service
from cod_doc.services.plan_service import UnknownModuleError
from cod_doc.services.serializers import task_to_dict
from cod_doc.services.story_lookup import story_id_for_task
from cod_doc.services.task_service import TaskRootError
from tests._json import as_json
from tests.services.test_plan_stream import AUTHOR, ensure, journal, proj  # noqa: F401
from tests.services.test_story_sections import _make_story

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


Proj = tuple["Session", ProjectId]


def add(s: Session, pid: ProjectId, title: str = "t", **kw: Any) -> str:
    return task_service.create(
        s, project_id=pid, title=title, type=TaskType.CHORE, priority=Priority.LOW, author=AUTHOR,
        **kw,
    ).task_id  # fmt: skip


def row(s: Session, task_id: str) -> dict[str, Any]:
    pid = s.scalars(select(TaskModel.project_id).where(TaskModel.task_id == task_id)).one()
    task = task_service.get(s, task_id, project_id=pid)
    assert task is not None
    return as_json(task_to_dict(task, session=s))


def home(s: Session, task_id: str) -> tuple[str, str | None, str | None]:
    r = row(s, task_id)
    return r["plan_scope"], r["module_key"], r["story_id"]


def plan_section(s: Session, pid: ProjectId) -> dict[str, int]:
    plan = plan_service.create_plan(
        s, project_id=pid, scope="rfc-1", principle=None, author=AUTHOR, id_prefix="RFC"
    )
    section = plan_service.create_section(
        s, project_id=pid, plan_scope="rfc-1", letter="A", title="A", author=AUTHOR
    )
    assert plan.row_id is not None
    assert section.row_id is not None
    return {"plan_id": plan.row_id, "section_id": section.row_id}


def test_story_root_takes_the_module_of_the_story(proj: Proj) -> None:  # noqa: F811
    s, pid = proj
    _make_story(s, pid, section_key="stock")
    first = add(s, pid, story_id="US-001")
    # Названный и совпавший модуль — не ошибка; явный префикс выигрывает у плана.
    second = add(s, pid, "t2", story_id="US-001", module="stock", id_prefix="OWN")
    assert (first, second) == ("WRK-001", "OWN-001")
    assert home(s, first) == home(s, second) == ("stream", "stock", "US-001")


def test_module_root_is_support_work(proj: Proj) -> None:  # noqa: F811
    s, pid = proj
    ensure(s, pid, "stock")
    before = journal(s)
    task_id = add(s, pid, module="stock")
    assert home(s, task_id) == ("stream", "stock", None)
    assert journal(s) == (before[0] + 1, before[1] + 1)
    context = context_service.context_get(
        s, project_id=pid, target_kind="task", target_id=task_id, depth="L1"
    )
    assert context["core"]["module"] == {"key": "stock", "title": "Запасы"}


def test_plan_root_is_unchanged(proj: Proj) -> None:  # noqa: F811
    s, pid = proj
    _make_story(s, pid)  # без модуля: с планом он не нужен
    where: dict[str, Any] = plan_section(s, pid)
    assert home(s, add(s, pid, **where)) == ("rfc-1", None, None)
    assert home(s, add(s, pid, "t2", story_id="US-001", **where)) == ("rfc-1", None, "US-001")
    assert plan_service.get_by_scope(s, "stream", project_id=pid) is None


@pytest.mark.parametrize(
    ("root", "error", "text"),
    [
        ({}, TaskRootError, r"plan_scope \+ section_letter, story_id, or module"),
        ({"plan_id": 1}, TaskRootError, "go together"),
        ({"section_id": 1}, TaskRootError, "go together"),
        ({"plan_id": 1, "section_id": 1, "module": "stock"}, TaskRootError, "not both"),
        ({"story_id": "US-001"}, TaskRootError, "story set-section US-001"),
        ({"story_id": "US-001", "module": "stock"}, TaskRootError, "has no module"),
        ({"story_id": "US-002", "module": "supply"}, TaskRootError, "belongs to module 'stock'"),
        ({"story_id": "US-404"}, ValueError, "unknown story"),
        ({"module": "nope"}, UnknownModuleError, "'nope' not found"),
        ({"story_id": "US-002", "module": "nope"}, UnknownModuleError, "'nope' not found"),
        ({"module": "stock", "task_id": "bad"}, ValueError, "bad"),
        ({"module": "stock", "id_prefix": "x"}, ValueError, "id_prefix"),
        ({"module": "stock", "blocked_by": ["X-1"]}, ValueError, "X-1"),
        ({"module": "stock", "affected_files": ["a\x00"]}, ValueError, "affects_files"),
    ],
)
def test_refusals_write_nothing(
    proj: Proj,  # noqa: F811
    root: dict[str, Any],
    error: type[Exception],
    text: str,
) -> None:
    s, pid = proj
    _make_story(s, pid, "US-001")
    _make_story(s, pid, "US-002", section_key="stock")
    before = journal(s)
    with pytest.raises(error, match=text):
        add(s, pid, **root)
    assert journal(s) == before
    assert list(s.scalars(select(PlanModel))) == []
    assert list(s.scalars(select(TaskModel))) == []


def test_story_move_takes_only_its_stream_tasks(proj: Proj) -> None:  # noqa: F811
    s, pid = proj
    _make_story(s, pid, section_key="stock")
    own, done = add(s, pid, story_id="US-001"), add(s, pid, "t2", story_id="US-001")
    task_service.complete(s, project_id=pid, task_id=done, author=AUTHOR)
    support = add(s, pid, "t3", module="stock")
    planned = add(s, pid, "t4", story_id="US-001", **plan_section(s, pid))

    def assign(key: str | None) -> None:
        story_service.assign_section(
            s, project_id=pid, story_id="US-001", key=key, author=AUTHOR, reason="move"
        )

    ensure(s, pid, "supply")
    before = journal(s)
    assign("supply")
    # История и две задачи: по ревизии и событию на запись.
    assert journal(s) == (before[0] + 3, before[1] + 3)
    assert [home(s, t)[1] for t in (own, done, support, planned)] == [
        "supply", "supply", "stock", None,
    ]  # fmt: skip
    assert home(s, planned)[0] == "rfc-1"

    before = journal(s)
    assign(None)
    assert home(s, own) == ("stream", "supply", "US-001")
    assert journal(s) == (before[0] + 1, before[1] + 1)
    assign("stock")
    assert home(s, own) == ("stream", "stock", "US-001")


def test_related_but_not_implementing_task_stays(proj: Proj) -> None:  # noqa: F811
    s, pid = proj
    _make_story(s, pid, section_key="stock")
    other = add(s, pid, module="stock")
    story_service.link(
        s, project_id=pid, story_id="US-001", to_kind=StoryLinkKind.TASK, to_ref=other,
        relation=StoryRelation.SPECIFIED_IN, author=AUTHOR,
    )  # fmt: skip
    story_service.assign_section(s, project_id=pid, story_id="US-001", key="supply", author=AUTHOR)
    assert home(s, other)[1] == "stock"


def test_merge_moves_story_and_support_tasks(proj: Proj) -> None:  # noqa: F811
    s, pid = proj
    _make_story(s, pid, section_key="stock")
    ids = [add(s, pid, story_id="US-001"), add(s, pid, "t2", module="stock")]
    story_service.merge_sections(
        s, project_id=pid, source_key="stock", target_key="supply", author=AUTHOR
    )
    assert [home(s, t)[1] for t in ids] == ["supply", "supply"]
    plan = plan_service.get_by_scope(s, "stream", project_id=pid)
    assert plan is not None
    assert plan.row_id is not None
    sections = plan_service.list_sections(s, plan.row_id, project_id=pid)
    assert [sec.title for sec in sections] == ["Supply"]


def test_module_filter(proj: Proj) -> None:  # noqa: F811
    s, pid = proj
    _make_story(s, pid, section_key="stock")
    story_task = add(s, pid, story_id="US-001")
    support = add(s, pid, "t2", module="stock")
    add(s, pid, "t3", module="supply")
    add(s, pid, "t4", **plan_section(s, pid))
    got = [t.task_id for t in task_service.list_for_project(s, pid, module="stock")]
    assert got == [story_task, support]
    assert task_service.count_for_project(s, pid, module="stock") == 2
    assert story_id_for_task(s, project_id=pid, task_id=support) is None
    with pytest.raises(UnknownModuleError):
        task_service.list_for_project(s, pid, module="nope")


def test_created_task_is_journalled_once(proj: Proj) -> None:  # noqa: F811
    """Первая задача модуля: план, секция и задача — по одной ревизии и событию."""
    s, pid = proj
    seen = journal(s)
    add(s, pid, module="stock")
    s.flush()
    kinds = s.scalars(select(RevisionModel.entity_kind).order_by(RevisionModel.row_id)).all()
    assert kinds[seen[0] :] == ["plan", "plan_section", "task"]
    events = s.scalars(select(ActivityEventModel.kind).order_by(ActivityEventModel.row_id)).all()
    assert events[seen[1] :] == ["plan.created", "plan.section_created", "task.created"]
