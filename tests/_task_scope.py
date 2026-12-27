"""``project_id`` для тестов с одним проектом в БД (STO-030).

Мутации задач требуют ``project_id``: ``task_id`` уникален в проекте, а не
во всей БД. Однопроектным фикстурам скоуп неинтересен, но передавать его
обязаны — хелпер отдаёт id единственного проекта и падает, если проектов
больше одного: там тест должен назвать проект сам.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.domain.entities import saved_row_id
from cod_doc.infra.models import ProjectModel

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def sole_project_id(session: Session) -> ProjectId:
    ids = list(session.execute(select(ProjectModel.row_id)).scalars())
    assert len(ids) == 1, f"ожидался один проект в БД, найдено {len(ids)}: назови проект явно"
    return ids[0]


def add_plan(db_path: str, scope: str, *, closed_tasks: int, open_tasks: int = 0) -> None:
    """План ``scope`` с ``closed_tasks`` закрытыми и ``open_tasks`` todo-задачами (TSR-019, TSR-029).

    Без задач вовсе — пустой план.
    """
    from cod_doc.domain.entities import Plan, PlanSection, Priority, TaskType
    from cod_doc.infra.db import make_engine, make_session_factory, transactional
    from cod_doc.infra.repositories import PlanRepository, PlanSectionRepository
    from cod_doc.services import task_service

    engine = make_engine(f"sqlite:///{db_path}")
    with transactional(make_session_factory(engine)) as session:
        pid = sole_project_id(session)
        plan = PlanRepository(session).add(Plan(project_id=pid, scope=scope, principle="x"))
        session.flush()
        section = PlanSectionRepository(session).add(
            PlanSection(plan_id=saved_row_id(plan), letter="A", title="A", slug="a", position=0)
        )
        session.flush()
        for i in range(closed_tasks):
            t = task_service.create(
                session,
                project_id=pid,
                plan_id=plan.row_id,
                section_id=section.row_id,
                title=f"{scope} task {i}",
                type=TaskType.FEATURE,
                priority=Priority.MEDIUM,
                author="human:test",
                id_prefix="OLD",
            )
            task_service.complete(session, task_id=t.task_id, author="human:test", project_id=pid)
        for i in range(open_tasks):
            task_service.create(
                session,
                project_id=pid,
                plan_id=plan.row_id,
                section_id=section.row_id,
                title=f"{scope} open task {i}",
                type=TaskType.FEATURE,
                priority=Priority.MEDIUM,
                author="human:test",
                id_prefix="IDLE",
            )
    engine.dispose()
