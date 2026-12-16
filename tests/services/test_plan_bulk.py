"""COD-075: bulk progress + ready_batch_for_project — constant-query aggregates."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cod_doc.domain.entities import (
    Plan,
    PlanSection,
    Priority,
    TaskType,
)
from cod_doc.domain.entities import Project as ProjectEntity
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.repositories import (
    PlanRepository,
    PlanSectionRepository,
    ProjectRepository,
)
from cod_doc.services import plan_service, task_service
from cod_doc.services.ready_service import ready_batch_for_project

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


def _seed_two_plans(session: Session) -> tuple[int, int, int]:
    now = datetime.now(UTC)
    proj = ProjectRepository(session).add(
        ProjectEntity(slug="bulk", title="Bulk", root_path="/tmp/b", config={})
    )
    proj.created = now
    proj.updated = now
    session.flush()
    p_id = proj.row_id

    plan_a = PlanRepository(session).add(
        Plan(project_id=p_id, scope="bulk-a", principle="test-first")
    )
    plan_a.created = now
    plan_a.last_updated = now
    plan_b = PlanRepository(session).add(
        Plan(project_id=p_id, scope="bulk-b", principle="test-first")
    )
    plan_b.created = now
    plan_b.last_updated = now
    session.flush()

    for plan, prefix in ((plan_a, "BLA"), (plan_b, "BLB")):
        section = PlanSectionRepository(session).add(
            PlanSection(
                plan_id=plan.row_id,
                letter="A",
                title="Core",
                slug=f"A-Core-{plan.scope}",
                position=0,
            )
        )
        for i in range(3):
            task_service.create(
                session,
                project_id=p_id,
                plan_id=plan.row_id,
                section_id=section.row_id,
                title=f"{plan.scope}-task-{i}",
                type=TaskType.FEATURE,
                priority=Priority.HIGH if i == 0 else Priority.LOW,
                author="human:test",
                id_prefix=prefix,
            )
    return p_id, plan_a.row_id, plan_b.row_id


def test_recalc_for_project_returns_one_entry_per_plan(
    engine_with_schema,  # type: ignore[no-untyped-def]
) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p_id, plan_a, plan_b = _seed_two_plans(session)
        out = plan_service.recalc_for_project(session, p_id)
    assert set(out.keys()) == {plan_a, plan_b}
    assert all(v.total == 3 for v in out.values())
    assert all(v.sections == [] for v in out.values())


def test_ready_batch_for_project_aggregates_across_plans(
    engine_with_schema,  # type: ignore[no-untyped-def]
) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p_id, _, _ = _seed_two_plans(session)
        # COR-043: сначала весь первый план очереди, затем второй.
        out = ready_batch_for_project(session, p_id, limit=4).tasks
    titles = [t.title for t in out]
    assert titles == ["bulk-a-task-0", "bulk-a-task-1", "bulk-a-task-2", "bulk-b-task-0"]


def test_ready_batch_for_project_queue_before_priority(
    engine_with_schema,  # type: ignore[no-untyped-def]
) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p_id, _, _ = _seed_two_plans(session)
        out = ready_batch_for_project(session, p_id).tasks
    priorities = [t.priority.value for t in out]
    # Приоритет решает внутри места в очереди, а не между местами.
    assert priorities == ["high", "low", "low"] * 2


def test_recalc_for_project_handles_empty_plan(
    engine_with_schema,  # type: ignore[no-untyped-def]
) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectRepository(session).add(
            ProjectEntity(slug="empty", title="Empty", root_path="/tmp/e", config={})
        )
        proj.created = now
        proj.updated = now
        session.flush()
        plan = PlanRepository(session).add(
            Plan(project_id=proj.row_id, scope="empty-plan", principle="test-first")
        )
        plan.created = now
        plan.last_updated = now
        session.flush()

        out = plan_service.recalc_for_project(session, proj.row_id)
    # Plan with no tasks may or may not appear depending on view definition;
    # if it does, totals must be 0.
    if plan.row_id in out:
        prog = out[plan.row_id]
        assert prog.total == 0
        assert prog.done == 0
