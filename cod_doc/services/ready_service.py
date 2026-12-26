"""Готовая к старту работа всего проекта в порядке единой очереди (COR-043).

Модуль стоит над ``plan_service`` и ``roadmap_service``: сам множество готовых задач не
определяет (view ``ready_tasks``) и сам не сортирует (``roadmap_service.task_order``).
Готовая работа одного плана — ``plan_service.ready_batch``, там порядок по приоритету.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select, text

from cod_doc.infra.models import TaskModel
from cod_doc.infra.repositories import TaskRepository
from cod_doc.services import roadmap_service
from cod_doc.services.plan_service import ReadyBatch, foreign_row_ids, project_root_path

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def ready_batch_for_project(
    session: Session,
    project_id: ProjectId,
    *,
    limit: int | None = None,
    local_only: bool = True,
) -> ReadyBatch:
    """Готовые задачи проекта: верх очереди работ — первым.

    Порядок тот же, что у ``roadmap_get``: место в очереди, секция, приоритет, task_id;
    готовая задача, которая держит работу выше, стоит на её месте. ``critical`` очередь
    не обгоняет — срочное наверх ставит человек (``queue_move``). При цикле зависимостей
    порядок тот же, но без подтягивания.

    ``local_only`` (RFC 27 F13) отбрасывает задачи, все файлы которых вне ``root_path``;
    их число — ``skipped_foreign``. ``limit`` режет после порядка и фильтра. Число
    запросов от размера проекта не зависит.
    """
    ready = {
        str(task_id): int(row_id)
        for task_id, row_id in session.execute(
            text(
                "SELECT rt.task_id, rt.row_id FROM ready_tasks rt "
                "JOIN plan p ON p.row_id = rt.plan_id "
                "WHERE rt.project_id = :pid AND p.project_id = :pid"
            ),
            {"pid": project_id},
        )
    }
    order = roadmap_service.task_order(session, project_id=project_id)
    row_ids = [ready[task_id] for task_id in order if task_id in ready]
    foreign: set[int] = set()
    if local_only:
        foreign = foreign_row_ids(session, row_ids, project_root_path(session, project_id))
        row_ids = [row_id for row_id in row_ids if row_id not in foreign]
    if limit is not None and limit > 0:
        row_ids = row_ids[:limit]
    to_domain = TaskRepository(session).to_domain
    tasks = {
        model.row_id: to_domain(model)
        for model in session.scalars(select(TaskModel).where(TaskModel.row_id.in_(row_ids)))
    }
    return ReadyBatch(
        tasks=[tasks[row_id] for row_id in row_ids if row_id in tasks],
        skipped_foreign=len(foreign),
    )
