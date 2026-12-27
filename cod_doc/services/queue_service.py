"""Единая очередь работ проекта: истории, планы RFC и задачи поддержки (COR-033).

Место — пара (вид, ref): история ``ready``/``in_progress``/``in_review``; план с
открытыми задачами, кроме потокового ``stream``; открытая задача поддержки, то есть
задача потокового плана без истории. ``backlog`` открытой задачей не считается.

Порядок — одно пространство дробных рангов на три колонки: ``plan.rank``,
``user_story.queue_rank``, ``task.queue_rank``. Равные ранги двух реплик разводит
``uid``, места без ранга идут в конце по приоритету и ref. Выход из очереди ранг не
стирает: вернувшееся место встаёт туда же.

Caller owns the transaction.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, TypedDict

from sqlalchemy import select
from sqlalchemy.orm import aliased

from cod_doc.domain.entities import (
    EntityKind,
    Priority,
    StoryLinkKind,
    StoryRelation,
    TaskStatus,
    UserStoryStatus,
    canonical_task_status,
)
from cod_doc.domain.roadmap import QueueItem, QueueItemKind, TransferHint
from cod_doc.infra import ordering
from cod_doc.infra.models import (
    DependencyModel,
    PlanModel,
    PlanSectionModel,
    StoryLinkModel,
    StorySectionModel,
    TaskModel,
    UserStoryModel,
)
from cod_doc.services import activity_service
from cod_doc.services.doc_events import publish
from cod_doc.services.plan_service import STREAM_SCOPE
from cod_doc.services.queue_events import QueueReordered

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

Address = tuple[QueueItemKind, str]
#: (без ранга, ранг | приоритет, uid | ref, вид, ref) — порядок, одинаковый на любой реплике.
QueueKey = tuple[int, str, str, str, str]

STORY_STATES: Final = (
    UserStoryStatus.READY.value,
    UserStoryStatus.IN_PROGRESS.value,
    UserStoryStatus.IN_REVIEW.value,
)
_CLOSED: Final = (TaskStatus.DONE.value, TaskStatus.CANCELLED.value)
_WORKING: Final = (TaskStatus.IN_PROGRESS_NEW.value, TaskStatus.IN_REVIEW.value)
_PRIORITY_ORDER: Final = {p.value: i for i, p in enumerate(Priority)}

#: Где лежит ранг места: вид сущности, модель, колонка ref, колонка ранга.
_QueueModel = UserStoryModel | PlanModel | TaskModel
_OWNERS: Final[Mapping[QueueItemKind, tuple[EntityKind, type[_QueueModel], str, str]]] = {
    QueueItemKind.STORY: (EntityKind.STORY, UserStoryModel, "story_id", "queue_rank"),
    QueueItemKind.PLAN: (EntityKind.PLAN, PlanModel, "scope", "rank"),
    QueueItemKind.TASK: (EntityKind.TASK, TaskModel, "task_id", "queue_rank"),
}


class QueueItemPayload(TypedDict):
    position: int
    kind: QueueItemKind
    ref: str
    title: str
    status: str
    module: str | None
    priority: Priority | None
    open_tasks: int
    total_tasks: int
    blocked: bool


class TransferHintPayload(TypedDict):
    task: str
    owner: str
    waiting: str
    text: str


def item_to_payload(i: QueueItem) -> QueueItemPayload:
    return {
        "position": i.position,
        "kind": i.kind,
        "ref": i.ref,
        "title": i.title,
        "status": i.status,
        "module": i.module,
        "priority": i.priority,
        "open_tasks": i.open_tasks,
        "total_tasks": i.total_tasks,
        "blocked": i.blocked,
    }


def hint_to_payload(h: TransferHint) -> TransferHintPayload:
    return {"task": h.task, "owner": h.owner, "waiting": h.waiting, "text": h.text}


class QueueError(ValueError):
    """Места в очереди нет или перестановка задана неверно."""


@dataclass(slots=True, eq=False)
class _Entry:
    kind: QueueItemKind
    ref: str
    title: str
    status: str
    module: str | None
    priority: str | None
    rank: str | None
    key: QueueKey
    open: int = 0
    total: int = 0
    free: int = 0  # открытые задачи, которые можно взять или которые уже в работе
    started: bool = False


def sort_key(
    kind: QueueItemKind, ref: str, *, rank: str | None, uid: str | None, priority: str | None
) -> QueueKey:
    if rank:
        return (0, rank, uid or "", kind.value, ref)
    order = _PRIORITY_ORDER.get(priority or "", len(_PRIORITY_ORDER))
    return (1, str(order), ref, kind.value, "")


def parse_address(address: str) -> Address:
    """``story:US-014`` → (вид, ref)."""
    kind, _, ref = address.partition(":")
    return _address(kind, ref)


def _address(kind: str, ref: str) -> Address:
    if kind not in QueueItemKind or not ref:
        raise QueueError(
            f"место очереди — story:<id>, plan:<scope> или task:<id>, а не {f'{kind}:{ref}'!r}"
        )
    return QueueItemKind(kind), ref


# --- чтение --------------------------------------------------------------------------


def story_owners(session: Session, project_id: ProjectId) -> dict[str, dict[str, QueueKey | None]]:
    """task_id → истории, которые задача реализует; ключ — ``None``, если история не в очереди."""
    owners: dict[str, dict[str, QueueKey | None]] = defaultdict(dict)
    rows = session.execute(
        select(
            StoryLinkModel.to_ref,
            UserStoryModel.story_id,
            UserStoryModel.status,
            UserStoryModel.priority,
            UserStoryModel.queue_rank,
            UserStoryModel.uid,
        )
        .join(UserStoryModel, UserStoryModel.row_id == StoryLinkModel.story_id)
        .where(
            UserStoryModel.project_id == project_id,
            StoryLinkModel.to_kind == StoryLinkKind.TASK.value,
            StoryLinkModel.relation == StoryRelation.IMPLEMENTED_BY.value,
        )
    )
    for task_id, ref, status, priority, rank, uid in rows:
        owners[task_id][ref] = (
            sort_key(QueueItemKind.STORY, ref, rank=rank, uid=uid, priority=priority)
            if status in STORY_STATES
            else None
        )
    return owners


def _load(session: Session, project_id: ProjectId) -> dict[Address, _Entry]:
    """Истории в очереди и все планы RFC, ещё без счётчиков задач."""
    entries: dict[Address, _Entry] = {}
    for ref, title, status, priority, rank, uid, module in session.execute(
        select(
            UserStoryModel.story_id,
            UserStoryModel.narrative,
            UserStoryModel.status,
            UserStoryModel.priority,
            UserStoryModel.queue_rank,
            UserStoryModel.uid,
            StorySectionModel.key,
        )
        .outerjoin(StorySectionModel, StorySectionModel.row_id == UserStoryModel.section_id)
        .where(UserStoryModel.project_id == project_id, UserStoryModel.status.in_(STORY_STATES))
    ):
        key = sort_key(QueueItemKind.STORY, ref, rank=rank, uid=uid, priority=priority)
        entries[QueueItemKind.STORY, ref] = _Entry(
            QueueItemKind.STORY, ref, title, status, module, priority, rank, key
        )
    for ref, principle, rank, uid in session.execute(
        select(PlanModel.scope, PlanModel.principle, PlanModel.rank, PlanModel.uid).where(
            PlanModel.project_id == project_id, PlanModel.scope != STREAM_SCOPE
        )
    ):
        key = sort_key(QueueItemKind.PLAN, ref, rank=rank, uid=uid, priority=None)
        entries[QueueItemKind.PLAN, ref] = _Entry(
            QueueItemKind.PLAN, ref, principle or ref, TaskStatus.TODO.value, None, None, rank, key
        )
    return entries


def _entries(session: Session, project_id: ProjectId) -> list[_Entry]:
    """Очередь по порядку. Число запросов от размера проекта не зависит."""
    session.flush()  # autoflush выключен, а колонки читаются мимо identity map
    entries = _load(session, project_id)
    owners = story_owners(session, project_id)
    waiting = set(
        session.scalars(
            select(DependencyModel.from_task_id)
            .join(TaskModel, TaskModel.row_id == DependencyModel.to_task_id)
            .where(
                TaskModel.project_id == project_id,
                TaskModel.status.not_in(_CLOSED),
                DependencyModel.kind == "blocks",
            )
        )
    )
    for row_id, ref, title, raw, priority, reason, rank, uid, scope, module in session.execute(
        select(
            TaskModel.row_id,
            TaskModel.task_id,
            TaskModel.title,
            TaskModel.status,
            TaskModel.priority,
            TaskModel.blocked_reason,
            TaskModel.queue_rank,
            TaskModel.uid,
            PlanModel.scope,
            StorySectionModel.key,
        )
        .join(PlanModel, PlanModel.row_id == TaskModel.plan_id)
        .join(PlanSectionModel, PlanSectionModel.row_id == TaskModel.section_id)
        .outerjoin(StorySectionModel, StorySectionModel.row_id == PlanSectionModel.module_id)
        .where(TaskModel.project_id == project_id)
    ):
        status = canonical_task_status(raw)
        is_open = status not in (*_CLOSED, TaskStatus.BACKLOG.value)
        homes: list[Address] = [(QueueItemKind.STORY, s) for s in owners.get(ref, ())]
        if scope != STREAM_SCOPE:
            homes.append((QueueItemKind.PLAN, scope))
        elif not homes and is_open:
            homes.append((QueueItemKind.TASK, ref))
            key = sort_key(QueueItemKind.TASK, ref, rank=rank, uid=uid, priority=priority)
            entries[QueueItemKind.TASK, ref] = _Entry(
                QueueItemKind.TASK, ref, title, status, module, priority, rank, key
            )
        working = status in _WORKING
        blocked = status == TaskStatus.BLOCKED.value or bool(reason) or row_id in waiting
        for entry in filter(None, map(entries.get, homes)):
            entry.total += 1
            entry.open += is_open
            entry.free += is_open and (working or not blocked)
            entry.started |= working or status == TaskStatus.DONE.value
    queue = []
    for entry in entries.values():
        if entry.kind is QueueItemKind.PLAN:
            if not entry.open:
                continue
            if entry.started:
                entry.status = TaskStatus.IN_PROGRESS_NEW.value
        queue.append(entry)
    return sorted(queue, key=lambda e: e.key)


def _item(entries: list[_Entry], index: int) -> QueueItem:
    e = entries[index]
    return QueueItem(
        position=index + 1,
        kind=e.kind,
        ref=e.ref,
        title=e.title,
        status=e.status,
        module=e.module,
        priority=Priority(e.priority) if e.priority else None,
        open_tasks=e.open,
        total_tasks=e.total,
        blocked=e.open > 0 and not e.free,
    )


def items(session: Session, *, project_id: ProjectId) -> tuple[QueueItem, ...]:
    """Очередь работ проекта по порядку."""
    entries = _entries(session, project_id)
    return tuple(_item(entries, i) for i in range(len(entries)))


def item_of_task(
    task_id: str,
    owners: Mapping[str, Mapping[str, QueueKey | None]],
    *,
    plan: str,
    plan_key: QueueKey,
    task_key: QueueKey,
) -> tuple[Address, QueueKey]:
    """Чьё место несёт задачу и ключ порядка.

    Потоковый план + история → история (из нескольких — первая в очереди), без истории →
    сама задача, иначе её план. История не в очереди места не имеет: порядок даёт план.
    """
    if plan != STREAM_SCOPE:
        return (QueueItemKind.PLAN, plan), plan_key
    stories = owners.get(task_id)
    if not stories:
        return (QueueItemKind.TASK, task_id), task_key
    queued = [(key, ref) for ref, key in stories.items() if key is not None]
    key, ref = min(queued, default=(plan_key, min(stories)))
    return (QueueItemKind.STORY, ref), key


def transfer_hints(session: Session, *, project_id: ProjectId) -> tuple[TransferHint, ...]:
    """Задачи, которые стоит передать истории, стоящей раньше владельца. Ничего не двигает."""
    position = {e.ref: i for i, e in enumerate(_entries(session, project_id)) if _is_story(e)}
    owners = story_owners(session, project_id)
    waiting_task, blocker = aliased(TaskModel), aliased(TaskModel)
    edges = session.execute(
        select(waiting_task.task_id, blocker.task_id)
        .select_from(DependencyModel)
        .join(waiting_task, waiting_task.row_id == DependencyModel.from_task_id)
        .join(blocker, blocker.row_id == DependencyModel.to_task_id)
        .where(
            waiting_task.project_id == project_id,
            blocker.project_id == project_id,
            DependencyModel.kind == "blocks",
            waiting_task.status.not_in(_CLOSED),
            blocker.status.not_in(_CLOSED),
        )
    )
    found = {
        (position[waiting], task, owner, waiting)
        for waiting_id, task in edges
        for waiting in owners.get(waiting_id, {})
        for owner in owners.get(task, {})
        if waiting in position
        and owner in position
        and waiting not in owners[task]
        and position[waiting] < position[owner]
    }
    return tuple(
        TransferHint(
            task=task,
            owner=owner,
            waiting=waiting,
            text=f"передать задачу {task} из {owner} в {waiting}: "
            f"{waiting} стоит раньше и ждёт эту задачу",
        )
        for _, task, owner, waiting in sorted(found)
    )


def _is_story(entry: _Entry) -> bool:
    return entry.kind is QueueItemKind.STORY


# --- запись --------------------------------------------------------------------------


def enter(session: Session, model: UserStoryModel | TaskModel) -> dict[str, str]:
    """Поставить новое место в конец очереди; поля — в ревизию и событие вызывающего.

    Пустой словарь — ранг уже есть или строка местом очереди не стала.
    """
    if model.queue_rank is not None:
        return {}
    if isinstance(model, UserStoryModel):
        if model.status not in STORY_STATES:
            return {}
    elif session.get_one(PlanModel, model.plan_id).scope != STREAM_SCOPE:
        return {}
    session.flush()
    model.queue_rank = ordering.rank_between(ordering.queue_last(session, model.project_id), None)
    session.flush()
    return {"queue_rank": model.queue_rank}


def move(
    session: Session,
    *,
    project_id: ProjectId,
    kind: str,
    ref: str,
    author: str,
    before: str | None = None,
    after: str | None = None,
    position: int | None = None,
    reason: str | None = None,
) -> QueueItem:
    """Переставить место и вернуть его на новой позиции.

    Ровно одна цель: ``before``/``after`` — адрес другого места (``story:US-014``) или
    ``position`` с 1 (больше длины — в конец). Место уже там — ничего не пишется.

    Ранг меняется у одной строки. Исключение — места без ранга перед целью: они стоят
    позади всех ранжированных, поэтому получают ранги в нынешнем порядке и перечислены в
    ``ranked`` ревизии и события. Из ничьей рангов (две реплики вставили в одно место)
    переставленное встаёт за её край, на ту сторону, что названа.
    """
    address = _address(kind, ref)
    if [before, after, position].count(None) != 2:  # noqa: PLR2004 — одна цель из трёх
        raise QueueError("нужна ровно одна цель: before, after или position")
    if position is not None and position < 1:
        raise QueueError(f"позиция считается с 1, а не {position}")
    entries = _entries(session, project_id)
    target = _require(session, project_id, entries, address)
    rest = [e for e in entries if e is not target]
    if position is not None:
        index = min(position - 1, len(rest))
    else:
        anchor = _require(
            session,
            project_id,
            entries,
            parse_address(before if before is not None else after or ""),
        )
        if anchor is target:
            raise QueueError(f"{kind}:{ref} нельзя переставить относительно себя")
        index = rest.index(anchor) + (after is not None)
    old_index, old_rank = entries.index(target), target.rank
    if index == old_index:
        return _item(entries, old_index)

    ranked = [e for e in rest[:index] if e.rank is None]
    tail = ordering.queue_last(session, project_id) if ranked else None
    for entry in ranked:
        tail = ordering.rank_between(tail, None)
        _write_rank(session, project_id, entry, tail)
    owner = _write_rank(
        session, project_id, target, _rank_at(rest, index, behind=after is not None)
    )
    session.flush()
    entries = _entries(session, project_id)
    moved = next(i for i, e in enumerate(entries) if (e.kind, e.ref) == address)
    fields: dict[str, object] = {
        "item": f"{kind}:{ref}",
        "position": {"from": old_index + 1, "to": moved + 1},
        "rank": {"from": old_rank, "to": target.rank},
        "before": before,
        "after": after,
        "ranked": [f"{e.kind}:{e.ref}" for e in ranked],
    }
    activity_service.write_revision_and_emit_event(
        session,
        project_id=project_id,
        entity_kind=_OWNERS[target.kind][0],
        entity_id=owner.row_id,
        author=author,
        diff=json.dumps({"op": "queue_move", **fields}, ensure_ascii=False, sort_keys=True),
        reason=reason or "queue_move",
        activity_kind="queue.moved",
        activity_scope_kind=_OWNERS[target.kind][0].value,
        activity_scope_id=ref,
        activity_payload=fields,
        activity_summary=f"Queue: {kind}:{ref} {old_index + 1} → {moved + 1}",
    )
    publish(QueueReordered(session, project_id))
    return _item(entries, moved)


def _rank_at(rest: list[_Entry], index: int, *, behind: bool) -> str:
    """Ранг места ``index`` среди остальных; ``behind`` — цель названа через ``after``."""
    left = rest[index - 1].rank if index else None
    right = rest[index].rank if index < len(rest) else None
    if left and right and left >= right:
        if behind:
            right = next((e.rank for e in rest[index:] if e.rank and e.rank > left), None)
        else:
            left = next((e.rank for e in rest[index - 1 :: -1] if e.rank and e.rank < right), None)
    return ordering.rank_between(left, right)


def _write_rank(session: Session, project_id: ProjectId, entry: _Entry, rank: str) -> _QueueModel:
    _, model, ref_column, rank_column = _OWNERS[entry.kind]
    row = session.scalars(
        select(model).filter_by(project_id=project_id, **{ref_column: entry.ref})
    ).one()
    assert isinstance(row, _QueueModel)
    setattr(row, rank_column, rank)
    entry.rank = rank
    return row


def _require(
    session: Session, project_id: ProjectId, entries: list[_Entry], address: Address
) -> _Entry:
    found = next((e for e in entries if (e.kind, e.ref) == address), None)
    if found is None:
        kind, ref = address
        raise QueueError(f"{kind}:{ref} не в очереди: {_why_absent(session, project_id, *address)}")
    return found


def _why_absent(session: Session, project_id: ProjectId, kind: QueueItemKind, ref: str) -> str:
    if kind is QueueItemKind.PLAN and ref == STREAM_SCOPE:
        return "потоковый план представлен своими историями и задачами поддержки"
    _, model, ref_column, _ = _OWNERS[kind]
    row = session.scalars(
        select(model).filter_by(project_id=project_id, **{ref_column: ref})
    ).first()
    if row is None:
        return "в проекте такого нет"
    if isinstance(row, UserStoryModel):
        return f"история в состоянии `{row.status}`, а в очереди — {', '.join(STORY_STATES)}"
    if not isinstance(row, TaskModel):
        return "в плане нет открытых задач"
    plan = session.get_one(PlanModel, row.plan_id).scope
    if plan != STREAM_SCOPE:
        return f"задачу ведёт её план, двигайте plan:{plan}"
    if stories := story_owners(session, project_id).get(ref):
        return f"задачу ведёт её история, двигайте story:{min(stories)}"
    return f"задача в состоянии `{row.status}`"
