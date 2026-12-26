"""Derived coverage status — combines acceptance + linked task progress."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cod_doc.domain.entities import TaskStatus, UserStoryStatus, canonical_task_status
from cod_doc.infra.repositories import StoryAcceptanceRepository

from ._internals import _require_story
from ._types import CoverageStatus, StoryCoverage
from .crud import list_tasks

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def coverage(session: Session, story_id: str, *, project_id: ProjectId) -> StoryCoverage:
    """Derive a coverage snapshot for a story. See [user-stories-graph.md §4]."""
    model = _require_story(session, story_id, project_id=project_id)

    all_acceptance = StoryAcceptanceRepository(session).list_for_story(model.row_id)
    # DEBT-022: снятый критерий — след решения, не обязательство: в знаменатель
    # не входит, иначе заменённый и невыполнимый критерий держал бы историю
    # вне приёмки навсегда.
    acceptance = [a for a in all_acceptance if a.superseded_by is None]
    acceptance_total = len(acceptance)
    acceptance_met = sum(1 for a in acceptance if a.met)

    impl_tasks = list_tasks(session, story_id, project_id=project_id)
    tasks_total = len(impl_tasks)
    tasks_done = sum(1 for t in impl_tasks if t.status.value == TaskStatus.DONE.value)
    # ADO-078: тот же дефект, что в `plan_service`, — «закрыто» было сведено к
    # `done`, и стори, чья последняя реализующая задача отменена, не доходила
    # до конца никогда. `cancelled` тоже терминален
    # (`task_status_machine.TERMINAL_STATUSES`), работы не требует и потому не
    # держит стори открытой.
    tasks_cancelled = sum(1 for t in impl_tasks if t.status.value == TaskStatus.CANCELLED.value)
    # По бакету: на легаси-написание `in-progress` было зашито и только оно,
    # так что после бэкфилла ADO-156 стори прыгала бы `not_started → done`
    # мимо `in_progress`.
    tasks_in_progress = sum(
        1 for t in impl_tasks if canonical_task_status(t.status) == TaskStatus.IN_PROGRESS_NEW.value
    )

    if model.status not in (UserStoryStatus.READY, UserStoryStatus.IN_PROGRESS):
        # COR-033: приёмка и доставка — решения, их из задач и отметок не выводят.
        derived = CoverageStatus(model.status)
    elif (
        # `tasks_done > 0` — намеренно строже, чем у плана: истории, все задачи
        # которой отменены, показывать на приёмке нечего.
        tasks_done > 0
        and tasks_done + tasks_cancelled == tasks_total
        and acceptance_met == acceptance_total
    ):
        derived = CoverageStatus.READY_FOR_REVIEW
    elif (
        tasks_done > 0
        or tasks_in_progress > 0
        or any(t.status is TaskStatus.IN_REVIEW for t in impl_tasks)
    ):
        derived = CoverageStatus.IN_PROGRESS
    else:
        derived = CoverageStatus.READY

    return StoryCoverage(
        story_id=story_id,
        status=derived,
        tasks_total=tasks_total,
        tasks_done=tasks_done,
        tasks_in_progress=tasks_in_progress,
        tasks_cancelled=tasks_cancelled,
        acceptance_total=acceptance_total,
        acceptance_met=acceptance_met,
        acceptance_superseded=len(all_acceptance) - acceptance_total,
    )
