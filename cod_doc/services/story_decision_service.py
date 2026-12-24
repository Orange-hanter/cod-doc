"""Решение человека по итогам проверки истории (COR-047, RFC 43 §10): принять или вернуть.

Состояние меняет только ``story_service.update_status`` — по шагам
``story_status_machine``; там же отказ, если есть неподтверждённый, непройденный или
нерабочий сценарий, поэтому страница истории и CLI подчиняются тому же правилу. Здесь —
промежуточные шаги и конец прогона.

Отдельных команд MCP и CLI нет: приёмка — решение человека, в терминале это
``cod-doc story`` с ``--author human:<имя>``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from cod_doc.domain.entities import UserStoryStatus
from cod_doc.services import scenario_run_service, story_service, task_status_machine
from cod_doc.services.human_decision import require_human

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.entities import Task, UserStory

_S = UserStoryStatus

#: Путь до приёмки от каждого состояния; пустой — история уже принята.
_TO_ACCEPTED: Final[dict[UserStoryStatus, tuple[UserStoryStatus, ...]]] = {
    _S.READY: (_S.IN_PROGRESS, _S.IN_REVIEW, _S.ACCEPTED),
    _S.IN_PROGRESS: (_S.IN_REVIEW, _S.ACCEPTED),
    _S.IN_REVIEW: (_S.ACCEPTED,),
    _S.ACCEPTED: (),
    _S.DELIVERED: (),
}
_TO_WORK: Final[dict[UserStoryStatus, tuple[UserStoryStatus, ...]]] = {
    _S.READY: (_S.IN_PROGRESS,),
    _S.IN_REVIEW: (_S.IN_PROGRESS,),
    _S.ACCEPTED: (_S.IN_PROGRESS,),
    _S.DELIVERED: (_S.ACCEPTED, _S.IN_PROGRESS),
}


class StoryDecisionError(ValueError):
    """Решение нельзя принять в нынешнем состоянии истории."""


def open_tasks(session: Session, *, project_id: int, story_id: str) -> list[Task]:
    """Незакрытые задачи истории: пока они есть, на приёмку её переводит исполнитель."""
    return [
        t
        for t in story_service.list_tasks(session, story_id, project_id=project_id)
        if not task_status_machine.is_terminal(t.status.value)
    ]


def accept(session: Session, *, project_id: int, story_id: str, author: str) -> UserStory:
    """Принять историю и закончить свой прогон.

    ``ready`` и ``in_progress`` без открытых задач сначала проходят через приёмку. Уже
    принятая или доставленная состояния не меняет: проверка подтвердила прежнее решение.
    Отказ приходит до первого шага, чтобы история не осталась на полпути.
    """
    require_human(author, "принять историю")
    story = _story(session, project_id, story_id)
    steps = _path(_TO_ACCEPTED, story, "принять")
    if len(steps) > 1:
        left = open_tasks(session, project_id=project_id, story_id=story_id)
        if left:
            listed = ", ".join(t.task_id for t in left)
            raise StoryDecisionError(f"{story_id} нельзя принять: открыты задачи {listed}")
    story_service.require_scenarios_pass(session, project_id, story_id)
    return _apply(session, project_id, story, steps, author, "проверено по сценариям")


def send_back(
    session: Session, *, project_id: int, story_id: str, author: str, reason: str
) -> UserStory:
    """Вернуть историю в работу с причиной и закончить свой прогон."""
    require_human(author, "вернуть историю")
    why = reason.strip()
    if not why:
        raise StoryDecisionError("для возврата нужна причина")
    story = _story(session, project_id, story_id)
    return _apply(session, project_id, story, _path(_TO_WORK, story, "вернуть"), author, why)


def _story(session: Session, project_id: int, story_id: str) -> UserStory:
    story = story_service.get(session, story_id, project_id=project_id)
    if story is None:
        raise story_service.StoryNotFoundError(story_id)
    return story


def _path(
    paths: dict[UserStoryStatus, tuple[UserStoryStatus, ...]], story: UserStory, action: str
) -> tuple[UserStoryStatus, ...]:
    if story.status not in paths:
        raise StoryDecisionError(f"{story.story_id} в состоянии `{story.status}`: {action} нельзя")
    return paths[story.status]


def _apply(
    session: Session,
    project_id: int,
    story: UserStory,
    steps: tuple[UserStoryStatus, ...],
    author: str,
    reason: str,
) -> UserStory:
    for status in steps:
        story = story_service.update_status(
            session,
            project_id=project_id,
            story_id=story.story_id,
            author=author,
            new_status=status,
            reason=reason,
        )
    sid = story.story_id
    if scenario_run_service.current(session, project_id=project_id, story_id=sid, author=author):
        scenario_run_service.finish(session, project_id=project_id, story_id=sid, author=author)
    return story
