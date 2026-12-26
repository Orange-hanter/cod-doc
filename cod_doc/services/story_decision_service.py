"""Решение человека по итогам проверки истории (COR-047, RFC 43 §10): принять или вернуть.

Состояние меняет только ``story_service.update_status`` — по шагам
``story_status_machine``; там же отказ, если есть неподтверждённый, непройденный или
нерабочий сценарий, поэтому страница истории и CLI подчиняются тому же правилу. Здесь —
промежуточные шаги, конец прогона и баг по сценарию, который не работает.

Отдельных команд MCP и CLI нет: приёмка — решение человека, в терминале это
``cod-doc story`` с ``--author human:<имя>``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Final

from sqlalchemy import select

from cod_doc.domain.entities import (
    Priority,
    ScenarioLinkKind,
    ScenarioRelation,
    ScenarioRunVerdict,
    TaskType,
    UserStoryStatus,
)
from cod_doc.infra.models import ScenarioLinkModel, ScenarioModel, TaskModel
from cod_doc.services import (
    scenario_run_service,
    scenario_service,
    story_service,
    story_verification_service,
    task_service,
    task_status_machine,
)
from cod_doc.services.human_decision import require_human

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.entities import Task, UserStory
    from cod_doc.domain.ids import ProjectId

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


def may_accept(status: UserStoryStatus) -> bool:
    return status in _TO_ACCEPTED


def may_send_back(status: UserStoryStatus) -> bool:
    return status in _TO_WORK


def open_tasks(session: Session, *, project_id: ProjectId, story: UserStory) -> list[Task]:
    """Незакрытые задачи, из-за которых историю ещё нельзя вести на приёмку.

    Если история уже на приёмке или принята, на приёмку её перевёл исполнитель и задачи
    решению не мешают.
    """
    if len(_TO_ACCEPTED.get(story.status, ())) <= 1:
        return []
    return [
        t
        for t in story_service.list_tasks(session, story.story_id, project_id=project_id)
        if not task_status_machine.is_terminal(t.status.value)
    ]


def accept(session: Session, *, project_id: ProjectId, story_id: str, author: str) -> UserStory:
    """Принять историю и закончить свой прогон.

    ``ready`` и ``in_progress`` без открытых задач сначала проходят через приёмку. Уже
    принятая или доставленная состояния не меняет: проверка подтвердила прежнее решение.
    Отказ приходит до первого шага, чтобы история не осталась на полпути.
    """
    require_human(author, "принять историю")
    story = _story(session, project_id, story_id)
    steps = _path(_TO_ACCEPTED, story, "принять")
    left = open_tasks(session, project_id=project_id, story=story)
    if left:
        listed = ", ".join(t.task_id or "" for t in left)
        raise StoryDecisionError(f"{story_id} нельзя принять: открыты задачи {listed}")
    story_service.require_scenarios_pass(session, project_id, story_id)
    return _apply(session, project_id, story, steps, author, "проверено по сценариям")


def send_back(
    session: Session, *, project_id: ProjectId, story_id: str, author: str, reason: str
) -> UserStory:
    """Вернуть историю в работу с причиной и закончить свой прогон."""
    require_human(author, "вернуть историю")
    why = reason.strip()
    if not why:
        raise StoryDecisionError("для возврата нужна причина")
    story = _story(session, project_id, story_id)
    return _apply(session, project_id, story, _path(_TO_WORK, story, "вернуть"), author, why)


def open_bug(session: Session, *, project_id: ProjectId, scenario_id: str) -> str | None:
    """Незакрытый баг, который проверяет этот сценарий; ``None`` — не заведён."""
    rows = session.execute(
        select(TaskModel.task_id, TaskModel.status)
        .join(ScenarioLinkModel, ScenarioLinkModel.to_ref == TaskModel.task_id)
        .join(ScenarioModel, ScenarioModel.row_id == ScenarioLinkModel.scenario_row_id)
        .where(
            ScenarioModel.project_id == project_id,
            ScenarioModel.scenario_id == scenario_id,
            ScenarioLinkModel.to_kind == ScenarioLinkKind.TASK.value,
            ScenarioLinkModel.relation == ScenarioRelation.VERIFIES.value,
            TaskModel.project_id == project_id,
            TaskModel.type == TaskType.BUG.value,
        )
        .order_by(TaskModel.row_id.desc())
    )
    return next((tid for tid, status in rows if not task_status_machine.is_terminal(status)), None)


def report_bug(
    session: Session, *, project_id: ProjectId, story_id: str, scenario_id: str, author: str
) -> str:
    """Завести на историю баг по сценарию, который не работает; уже заведён — вернуть его.

    До COR-016 это обычная задача ``bug``. Сценарий связан с ней ``verifies``: по нему и
    проверяют исправление.
    """
    require_human(author, "завести баг по итогам проверки")
    checks = story_verification_service.get(session, project_id=project_id, story_id=story_id)
    check = next((s for s in checks.scenarios if s.scenario_id == scenario_id), None)
    last = check.last_result if check else None
    if check is None or last is None or last.verdict is not ScenarioRunVerdict.FAILED:
        raise StoryDecisionError(f"{scenario_id} не отмечен как нерабочий: баг заводить не о чем")
    existing = open_bug(session, project_id=project_id, scenario_id=scenario_id)
    if existing is not None:
        return existing
    if checks.module is None:
        raise StoryDecisionError(
            f"у {story_id} нет модуля: сначала назначьте его, потом заводите баг"
        )
    expected = json.loads(last.checked_text)["expected"]
    task = task_service.create(
        session,
        project_id=project_id,
        story_id=story_id,
        title=f"{scenario_id} не работает: {check.title}",
        type=TaskType.BUG,
        priority=Priority.HIGH,
        author=author,
        description=(
            f"Проверка истории {story_id}, версия {last.app_version}.\n\n"
            f"Ожидалось: {expected}\n\nУвидели: {last.seen}"
        ),
        acceptance=f"- Сценарий {scenario_id} проходит на исправленной версии.",
    )
    assert task.task_id is not None
    scenario_service.link(
        session,
        project_id=project_id,
        scenario_id=scenario_id,
        to_kind=ScenarioLinkKind.TASK,
        to_ref=task.task_id,
        relation=ScenarioRelation.VERIFIES,
        author=author,
    )
    return task.task_id


def _story(session: Session, project_id: ProjectId, story_id: str) -> UserStory:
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
    project_id: ProjectId,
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
