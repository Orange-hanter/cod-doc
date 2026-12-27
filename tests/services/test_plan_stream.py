"""IDE-009: потоковый план — один на проект, секция на модуль, секция уходит с модулем."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select

from cod_doc.domain.entities import Priority, TaskType
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel, PlanSectionModel, RevisionModel, TaskModel
from cod_doc.services import plan_service, story_service, task_service
from cod_doc.services.plan_service import ModuleHasTasksError, UnknownModuleError
from tests.services.test_story_sections import _seed_project

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:test"


@pytest.fixture
def proj(engine_with_schema: Any) -> Iterator[tuple[Session, int]]:
    with transactional(make_session_factory(engine_with_schema)) as s:
        pid = _seed_project(s)
        for key, title in (("stock", "Запасы"), ("supply", "Supply")):
            story_service.create_section(s, project_id=pid, key=key, title=title, author=AUTHOR)
        yield s, pid


def journal(s: Session) -> tuple[int, int]:
    """Число ревизий и событий: «ничего не записано» и «одна запись» считаются по нему."""
    s.flush()
    return (
        s.scalar(select(func.count()).select_from(RevisionModel)) or 0,
        s.scalar(select(func.count()).select_from(ActivityEventModel)) or 0,
    )


def ensure(s: Session, pid: ProjectId, key: str) -> Any:
    return plan_service.ensure_module_section(s, project_id=pid, module_key=key, author=AUTHOR)


def add_task(s: Session, pid: ProjectId, section: Any, title: str) -> str:
    return task_service.create(
        s, project_id=pid, plan_id=section.plan_id, section_id=section.row_id, title=title,
        type=TaskType.CHORE, priority=Priority.LOW, author=AUTHOR,
    ).task_id  # fmt: skip


def section_of(s: Session, task_id: str) -> int:
    return s.scalars(select(TaskModel.section_id).where(TaskModel.task_id == task_id)).one()


def test_ensure_is_idempotent(proj: tuple[Session, ProjectId]) -> None:
    s, pid = proj
    before = journal(s)
    section = ensure(s, pid, "stock")
    # План и секция — по одной ревизии и одному событию.
    assert journal(s) == (before[0] + 2, before[1] + 2)
    assert (section.letter, section.title) == ("A", "Запасы")
    plan = plan_service.get_by_scope(s, "stream", project_id=pid)
    assert plan is not None
    assert (plan.principle, plan.id_prefix) == ("stream: работы без RFC", "WRK")

    before = journal(s)
    assert ensure(s, pid, "stock").row_id == section.row_id
    assert plan_service.ensure_stream_plan(s, project_id=pid, author=AUTHOR).row_id == plan.row_id
    assert journal(s) == before
    assert add_task(s, pid, section, "x") == "WRK-001"


def test_unknown_module_writes_nothing(proj: tuple[Session, ProjectId]) -> None:
    s, pid = proj
    before = journal(s)
    with pytest.raises(UnknownModuleError, match="'nope'"):
        ensure(s, pid, "nope")
    assert plan_service.get_by_scope(s, "stream", project_id=pid) is None
    assert journal(s) == before


def test_user_plan_is_reused_and_letters_go_past_z(proj: tuple[Session, ProjectId]) -> None:
    s, pid = proj
    own = plan_service.create_plan(
        s, project_id=pid, scope="stream", principle="мой", author=AUTHOR, id_prefix="OWN"
    )
    for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ".replace("C", ""):
        plan_service.create_section(
            s, project_id=pid, plan_scope="stream", letter=letter, title=letter, author=AUTHOR
        )
    first, second = ensure(s, pid, "stock"), ensure(s, pid, "supply")
    assert first.plan_id == second.plan_id == own.row_id
    assert (first.letter, second.letter) == ("C", "AA")
    plan = plan_service.get_by_scope(s, "stream", project_id=pid)
    assert plan is not None
    assert (plan.principle, plan.id_prefix) == ("мой", "OWN")


def test_merge_moves_tasks_of_every_status(proj: tuple[Session, ProjectId]) -> None:
    s, pid = proj
    source = ensure(s, pid, "stock")
    todo, done = add_task(s, pid, source, "a"), add_task(s, pid, source, "b")
    task_service.complete(s, project_id=pid, task_id=done, author=AUTHOR)
    story_service.merge_sections(
        s, project_id=pid, source_key="stock", target_key="supply", author=AUTHOR
    )
    target = ensure(s, pid, "supply")
    assert section_of(s, todo) == section_of(s, done) == target.row_id
    assert [r.row_id for r in s.scalars(select(PlanSectionModel))] == [target.row_id]


def test_merge_without_tasks_opens_no_target_section(proj: tuple[Session, ProjectId]) -> None:
    s, pid = proj
    ensure(s, pid, "stock")
    story_service.merge_sections(
        s, project_id=pid, source_key="stock", target_key="supply", author=AUTHOR
    )
    assert list(s.scalars(select(PlanSectionModel))) == []


def test_delete_module_is_refused_while_its_section_has_tasks(
    proj: tuple[Session, ProjectId],
) -> None:
    s, pid = proj
    section = ensure(s, pid, "stock")
    for title in ("a", "b"):
        add_task(s, pid, section, title)
    before = journal(s)
    with pytest.raises(ModuleHasTasksError, match=r"2 task\(s\)") as exc:
        story_service.delete_section(s, project_id=pid, key="stock", author=AUTHOR)
    assert exc.value.task_count == 2
    assert journal(s) == before
    assert story_service.get_section(s, pid, "stock") is not None

    ensure(s, pid, "supply")
    story_service.delete_section(s, project_id=pid, key="supply", author=AUTHOR)
    assert [r.row_id for r in s.scalars(select(PlanSectionModel))] == [section.row_id]


def test_two_bound_sections_left_by_a_sync_are_both_merged(proj: tuple[Session, ProjectId]) -> None:
    """Две реплики завели секцию одному модулю: после pull их две, и обе — модуля."""
    s, pid = proj
    first = ensure(s, pid, "stock")
    twin = plan_service.create_section(
        s, project_id=pid, plan_scope="stream", letter="B", title="Запасы", author=AUTHOR
    )
    s.get_one(PlanSectionModel, twin.row_id).module_id = first.module_id
    assert ensure(s, pid, "stock").row_id == first.row_id
    ids = [add_task(s, pid, first, "a"), add_task(s, pid, twin, "b")]
    story_service.merge_sections(
        s, project_id=pid, source_key="stock", target_key="supply", author=AUTHOR
    )
    target = ensure(s, pid, "supply")
    assert [section_of(s, t) for t in ids] == [target.row_id] * 2
