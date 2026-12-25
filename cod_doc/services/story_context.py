"""Задачи и вопросы истории для пакета ``context_get(story)`` (COR-004, RFC 43 §3.3).

Карточка и порядок задачи (``task_cards``, ``task_order``) общие с пакетами вопроса и ADR.

Рёбра читает только ``relation_service``: здесь их отбор, поля и порядок. Бюджет
пакета накладывает ``context_service``.

``why`` записи говорит, откуда она взялась:

- ``task:implemented_by`` — задача реализует историю (граф или прежний ``story_link``);
- ``task:fixes`` — баг чинит сценарий, который проверяет историю или её критерий
  (тип отношения заводит COR-015; до него таких рёбер нет);
- ``question:<about|blocks>:<ref>`` — вопрос стоит на истории, её критерии или задаче.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from sqlalchemy import select

from cod_doc.domain.entities import Priority, QuestionStatus
from cod_doc.domain.relations import RefKind
from cod_doc.infra.models import OpenQuestionModel, TaskModel
from cod_doc.services import relation_service
from cod_doc.services.task_status_machine import is_terminal, normalise

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.infra.models import UserStoryModel

_RESOLUTION_EXCERPT_CHARS = 600
_PRIORITY_ORDER: Final = {p.value: i for i, p in enumerate(Priority)}
#: Цели вопроса от ближней к дальней: у вопроса с несколькими рёбрами ``why`` — ближняя.
_TARGET_ORDER: Final = (RefKind.STORY, RefKind.CRITERION, RefKind.TASK)
#: ``blocks`` раньше ``about``: блокировка важнее упоминания.
_QUESTION_TYPES: Final = ("blocks", "about")


def _rank(priority: str | None) -> int:
    return _PRIORITY_ORDER.get(priority or "", len(_PRIORITY_ORDER))


def _own_targets(story: UserStoryModel) -> set[tuple[RefKind, str]]:
    """История и все её критерии как цели рёбер."""
    criteria = {(RefKind.CRITERION, f"{story.story_id}#{a.position}") for a in story.acceptance}
    return {(RefKind.STORY, story.story_id), *criteria}


def _fixing_tasks(session: Session, project_id: ProjectId, story: UserStoryModel) -> set[str]:
    """Баги, что чинят сценарии истории; без рёбер ``fixes`` ``verifies`` не читается."""
    fixes = relation_service.edges(
        session,
        project_id=project_id,
        type_name="fixes",
        from_kind=RefKind.TASK,
        to_kinds=frozenset({RefKind.SCENARIO}),
    )
    if not fixes:
        return set()
    own = _own_targets(story)
    scenarios = {
        source.key
        for source, target in relation_service.edges(
            session,
            project_id=project_id,
            type_name="verifies",
            from_kind=RefKind.SCENARIO,
            to_kinds=frozenset({RefKind.STORY, RefKind.CRITERION}),
        )
        if (target.kind, target.key) in own
    }
    return {task.key for task, scenario in fixes if scenario.key in scenarios}


def task_cards(
    session: Session, project_id: ProjectId, task_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """Карточки задач по ``task_id``; у задачи, которой нет в БД, поля — ``None``."""
    cards: dict[str, dict[str, Any]] = {
        task_id: {
            "title": None,
            "task_id": task_id,
            "status": None,
            "type": None,
            "priority": None,
        }
        for task_id in task_ids
    }
    rows = session.execute(
        select(
            TaskModel.task_id,
            TaskModel.title,
            TaskModel.status,
            TaskModel.type,
            TaskModel.priority,
        ).where(TaskModel.project_id == project_id, TaskModel.task_id.in_(cards))
    )
    for task_id, title, status, type_, priority in rows:
        cards[task_id] |= {
            "title": title,
            "status": normalise(status),
            "type": type_,
            "priority": priority,
        }
    return cards


def task_order(card: Mapping[str, Any]) -> tuple[bool, bool, int, str]:
    """Ключ порядка задач пакета: открытые, приоритет, ``task_id``; отсутствующие — в конце."""
    status = card["status"]
    missing = status is None
    closed = not missing and is_terminal(status)
    return missing, closed, _rank(card["priority"]), card["task_id"]


def story_tasks(
    session: Session,
    project_id: ProjectId,
    story: UserStoryModel,
    views: Iterable[relation_service.RelationView],
) -> list[dict[str, Any]]:
    """Задачи истории: открытые первыми, затем приоритет и ``task_id``.

    ``views`` — уже прочитанные связи истории. Ссылка на задачу, которой нет в БД,
    держит ту же форму с ``status``/``type`` = ``None`` и идёт последней.
    """
    why = dict.fromkeys(_fixing_tasks(session, project_id, story), "task:fixes")
    why |= {
        v.other.key: "task:implemented_by"
        for v in views
        if v.type == "implemented_by" and v.other and v.other.kind is RefKind.TASK
    }
    cards = task_cards(session, project_id, why)
    return [
        {
            "ref": f"task:{task_id}",
            "title": card["title"],
            "why": why[task_id],
            "resolved": card["status"] is not None,
            **{k: v for k, v in card.items() if k != "title"},
        }
        for task_id, card in sorted(cards.items(), key=lambda item: task_order(item[1]))
    ]


def _answer(question: OpenQuestionModel) -> str | None:
    """Текст ответа; закрытый без текста вопрос отвечает выбранным вариантом."""
    chosen = next((o.title for o in question.options if o.chosen), None)
    return question.resolution or chosen


def story_questions(
    session: Session, project_id: ProjectId, story: UserStoryModel, task_ids: Iterable[str]
) -> list[dict[str, Any]]:
    """Вопросы ``about``/``blocks`` на историю, её критерии и задачи ``task_ids``.

    Открытые — все; решённые — только те, что стоят на самой истории или критерии:
    их ответ меняет её требования. Снятые (``dropped``) ответа не несут и не идут.
    Порядок: открытые первыми, затем приоритет и ``question_id``.
    """
    own = _own_targets(story)
    targets = own | {(RefKind.TASK, task_id) for task_id in task_ids}
    found: dict[str, list[tuple[int, int, str, str, bool]]] = {}
    for type_order, relation in enumerate(_QUESTION_TYPES):
        for question, target in relation_service.edges(
            session,
            project_id=project_id,
            type_name=relation,
            from_kind=RefKind.QUESTION,
            to_kinds=frozenset(_TARGET_ORDER),
        ):
            address = (target.kind, target.key)
            if address in targets:
                edge = (
                    _TARGET_ORDER.index(target.kind),
                    type_order,
                    str(target),
                    relation,
                    address in own,
                )
                found.setdefault(question.key, []).append(edge)
    rows = session.scalars(
        select(OpenQuestionModel).where(
            OpenQuestionModel.project_id == project_id, OpenQuestionModel.question_id.in_(found)
        )
    )
    out: list[dict[str, Any]] = []
    for row in rows:
        _, _, target_ref, relation, direct = min(found[row.question_id])
        is_open = row.status == QuestionStatus.OPEN.value
        if not is_open and not (direct and row.status == QuestionStatus.RESOLVED.value):
            continue
        resolution = None if is_open else _answer(row)
        if resolution and len(resolution) > _RESOLUTION_EXCERPT_CHARS:
            resolution = resolution[:_RESOLUTION_EXCERPT_CHARS] + "…"
        out.append(
            {
                "ref": f"question:{row.question_id}",
                "title": row.title,
                "why": f"question:{relation}:{target_ref}",
                "resolved": True,
                "question_id": row.question_id,
                "status": row.status,
                "priority": row.priority,
                "resolution": resolution,
                "resolved_by_adr": row.resolved_by_adr,
            }
        )
    out.sort(
        key=lambda q: (
            q["status"] != QuestionStatus.OPEN.value,
            _rank(q["priority"]),
            q["question_id"],
        )
    )
    return out


def open_question_hints(questions: Iterable[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Открытые вопросы пакета в форме ``hints.open_questions``."""
    hints = [
        {
            "question_id": q["question_id"],
            "title": q["title"],
            "status": q["status"],
            "priority": q["priority"],
            "relation": q["why"].split(":", 2)[1],
        }
        for q in questions
        if q["status"] == QuestionStatus.OPEN.value
    ]
    return hints[:limit]
