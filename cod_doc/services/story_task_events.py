"""Взятая задача переводит свою готовую историю в работу (COR-033): подписчик ``TaskCheckedOut``."""

from __future__ import annotations

from sqlalchemy import select

from cod_doc.domain.entities import StoryLinkKind, StoryRelation, UserStoryStatus
from cod_doc.infra.models import StoryLinkModel, UserStoryModel
from cod_doc.services import doc_events, story_service
from cod_doc.services.task_events import TaskCheckedOut


def on_task_checked_out(event: TaskCheckedOut) -> None:
    ready = event.session.scalars(
        select(UserStoryModel.story_id)
        .join(StoryLinkModel, StoryLinkModel.story_id == UserStoryModel.row_id)
        .where(
            UserStoryModel.project_id == event.project_id,
            UserStoryModel.status == UserStoryStatus.READY.value,
            StoryLinkModel.to_kind == StoryLinkKind.TASK.value,
            StoryLinkModel.to_ref == event.task_id,
            StoryLinkModel.relation == StoryRelation.IMPLEMENTED_BY.value,
        )
        .distinct()
    ).all()
    for story_id in ready:
        story_service.update_status(
            event.session,
            project_id=event.project_id,
            story_id=story_id,
            new_status=UserStoryStatus.IN_PROGRESS,
            author=event.author,
            reason=f"checkout {event.task_id}",
        )


def register() -> None:
    doc_events.subscribe(TaskCheckedOut, on_task_checked_out)
