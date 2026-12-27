"""Задачи и вопросы истории для пакета ``context_get(story)`` (COR-004, RFC 43 §3.3).

Карточка и порядок задачи (``task_cards``, ``task_order``) общие с пакетами вопроса и ADR.

Рёбра читает только ``relation_service``: здесь их отбор, поля и порядок. Бюджет
пакета накладывает ``context_service``.

``why`` записи говорит, откуда она взялась:

- ``task:implemented_by`` — задача реализует историю (граф или прежний ``story_link``);
- ``task:fixes`` — баг чинит сценарий, который проверяет историю или её критерий
  (тип отношения заводит COR-015; до него таких рёбер нет);
- ``question:<about|blocks|addressed_by>:<ref>`` — вопрос стоит на истории, её критерии
  или задаче; ``addressed_by`` — задача выполняет ответ.
- ``design:<тип>`` — макет истории, ``design:designed_in:criterion:<ref>`` — её критерия
  (COR-009).

Открытая задача называет незакрытые задачи, которых ждёт (``blocked_by``), а на L2 несёт
описание и критерии приёмки (``open_task_texts``, COR-053).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, TypedDict

from sqlalchemy import select
from sqlalchemy.orm import aliased

from cod_doc.domain.entities import Priority, QuestionStatus
from cod_doc.domain.relations import RefKind
from cod_doc.infra.models import DependencyModel, OpenQuestionModel, TaskModel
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
#: ``blocks`` раньше ``about``: блокировка важнее упоминания. ``addressed_by`` ведёт
#: только на задачу: она заведена по ответу, и без него её смысл не виден.
_QUESTION_TYPES: Final = ("blocks", "about", "addressed_by")


class TaskCard(TypedDict):
    """Карточка задачи в пакете; у задачи, которой нет в БД, всё кроме id — ``None``."""

    title: str | None
    task_id: str
    status: str | None
    type: str | None
    priority: str | None


class TaskBlocker(TypedDict):
    task_id: str
    status: str


class TaskTexts(TypedDict):
    description: str | None
    acceptance: str | None


class StoryTaskEntry(TypedDict):
    ref: str
    title: str | None
    why: str
    resolved: bool
    task_id: str
    status: str | None
    type: str | None
    priority: str | None
    blocked_by: list[TaskBlocker]


class QuestionEntry(TypedDict):
    ref: str
    title: str
    why: str
    resolved: bool
    question_id: str
    status: str
    priority: str
    resolution: str | None
    resolved_by_adr: str | None


class DesignEntry(TypedDict):
    ref: str
    title: str | None
    why: str
    resolved: bool
    note: str | None


class OpenQuestionHint(TypedDict):
    question_id: str
    title: str
    status: str
    priority: str
    relation: str


def _rank(priority: object) -> int:
    return _PRIORITY_ORDER.get(str(priority or ""), len(_PRIORITY_ORDER))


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
) -> dict[str, TaskCard]:
    """Карточки задач по ``task_id``; у задачи, которой нет в БД, поля — ``None``."""
    cards: dict[str, TaskCard] = {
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
        cards[task_id] = {
            "title": title,
            "task_id": task_id,
            "status": normalise(status),
            "type": type_,
            "priority": priority,
        }
    return cards


def task_order(card: Mapping[str, object]) -> tuple[bool, bool, int, str]:
    """Ключ порядка задач пакета: открытые, приоритет, ``task_id``; отсутствующие — в конце."""
    status = card["status"]
    missing = status is None
    closed = not missing and is_terminal(str(status))
    return missing, closed, _rank(card["priority"]), str(card["task_id"])


def _is_open(status: str | None) -> bool:
    """Задача есть в БД и не закрыта."""
    return status is not None and not is_terminal(status)


def _open_blockers(
    session: Session, project_id: ProjectId, task_ids: Iterable[str]
) -> dict[str, list[TaskBlocker]]:
    """Незакрытые задачи, которых ждут ``task_ids``: рёбра ``blocks``, одним запросом.

    Закрытость — как в ``task_service.open_blockers``: ``done`` и ``cancelled``.
    """
    waiting, blocker = aliased(TaskModel), aliased(TaskModel)
    rows = session.execute(
        select(waiting.task_id, blocker.task_id, blocker.status)
        .select_from(DependencyModel)
        .join(waiting, waiting.row_id == DependencyModel.from_task_id)
        .join(blocker, blocker.row_id == DependencyModel.to_task_id)
        .where(
            waiting.project_id == project_id,
            waiting.task_id.in_(list(task_ids)),
            DependencyModel.kind == "blocks",
        )
        .order_by(blocker.task_id)
    )
    found: dict[str, list[TaskBlocker]] = {}
    for task_id, blocker_id, status in rows:
        if _is_open(status):
            found.setdefault(task_id, []).append(
                {"task_id": blocker_id, "status": normalise(status)}
            )
    return found


def open_task_texts(
    session: Session, project_id: ProjectId, tasks: Iterable[StoryTaskEntry]
) -> dict[str, TaskTexts]:
    """Описание и критерии приёмки открытых задач по ``task_id``."""
    wanted = [t["task_id"] for t in tasks if _is_open(t["status"])]
    rows = session.execute(
        select(TaskModel.task_id, TaskModel.description, TaskModel.acceptance).where(
            TaskModel.project_id == project_id, TaskModel.task_id.in_(wanted)
        )
    )
    return {
        task_id: {"description": description or None, "acceptance": acceptance or None}
        for task_id, description, acceptance in rows
    }


def story_tasks(
    session: Session,
    project_id: ProjectId,
    story: UserStoryModel,
    views: Iterable[relation_service.RelationView],
) -> list[StoryTaskEntry]:
    """Задачи истории: открытые первыми, затем приоритет и ``task_id``.

    ``views`` — уже прочитанные связи истории. Ссылка на задачу, которой нет в БД,
    держит ту же форму с ``status``/``type`` = ``None`` и идёт последней. ``blocked_by``
    у закрытой и отсутствующей задачи пуст: ждать ей нечего.
    """
    why = dict.fromkeys(_fixing_tasks(session, project_id, story), "task:fixes")
    why |= {
        v.other.key: "task:implemented_by"
        for v in views
        if v.type == "implemented_by" and v.other and v.other.kind is RefKind.TASK
    }
    cards = task_cards(session, project_id, why)
    ordered = sorted(cards.values(), key=task_order)
    blockers = _open_blockers(
        session, project_id, [c["task_id"] for c in ordered if _is_open(c["status"])]
    )
    return [
        {
            "ref": f"task:{card['task_id']}",
            "title": card["title"],
            "why": why[card["task_id"]],
            "resolved": card["status"] is not None,
            "task_id": card["task_id"],
            "status": card["status"],
            "type": card["type"],
            "priority": card["priority"],
            "blocked_by": blockers.get(card["task_id"], []),
        }
        for card in ordered
    ]


def story_design(
    story_id: str,
    views: Iterable[relation_service.RelationView],
    criteria: Mapping[int, Iterable[relation_service.RelationView]],
) -> list[DesignEntry]:
    """Макеты истории, затем её критериев по порядку; ``criteria`` — связи по позиции.

    Один узел у истории и у критерия — две записи: ``why`` говорит, что именно он рисует.
    ``note`` связи — единственное описание макета: имени узла cod-doc не знает.
    """
    sources = [("", v) for v in views]
    sources += [
        (f":criterion:{story_id}#{position}", v)
        for position, found in sorted(criteria.items())
        for v in found
    ]
    return [
        {
            "ref": v.other_ref,
            "title": v.other_title,
            "why": f"design:{v.label}{suffix}",
            "resolved": v.resolved,
            "note": v.note,
        }
        for suffix, v in sources
        if v.other and v.other.kind is RefKind.DESIGN
    ]


def _answer(question: OpenQuestionModel) -> str | None:
    """Текст ответа; закрытый без текста вопрос отвечает выбранным вариантом."""
    chosen = next((o.title for o in question.options if o.chosen), None)
    return question.resolution or chosen


def story_questions(
    session: Session, project_id: ProjectId, story: UserStoryModel, task_ids: Iterable[str]
) -> list[QuestionEntry]:
    """Вопросы на историю, её критерии и задачи ``task_ids`` (связи ``_QUESTION_TYPES``).

    Решённые идут с ответом: он меняет требования истории или работу задачи (COR-053).
    Снятые (``dropped``) ответа не несут и не идут. Порядок: открытые, решённые на саму
    историю и критерии, решённые на задачи; внутри — приоритет и ``question_id``.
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
    out: list[QuestionEntry] = []
    on_story: set[str] = set()
    for row in rows:
        _, _, target_ref, relation, direct = min(found[row.question_id])
        is_open = row.status == QuestionStatus.OPEN.value
        if not is_open and row.status != QuestionStatus.RESOLVED.value:
            continue
        if direct:
            on_story.add(row.question_id)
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
            q["status"] != QuestionStatus.OPEN.value and q["question_id"] not in on_story,
            _rank(q["priority"]),
            q["question_id"],
        )
    )
    return out


def open_question_hints(questions: Iterable[QuestionEntry], limit: int) -> list[OpenQuestionHint]:
    """Открытые вопросы пакета в форме ``hints.open_questions``."""
    hints: list[OpenQuestionHint] = [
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
