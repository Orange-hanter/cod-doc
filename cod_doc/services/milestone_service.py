"""Вехи проекта: результат из нескольких историй (RFC 43 §8.7, COR-040).

У вехи есть горизонт — сейчас, дальше, потом — и нет даты. Состав — рёбра
``requires`` (обязательное) и ``includes`` (войдёт, если успеет) к историям и
секциям плана: работа, у которой историй ещё нет, стоит в вехе секцией.

Веха достигнута, когда сделано всё обязательное: история — ``delivered``,
секция — закрыты все её задачи. Состояние каждый раз выводится из статусов,
отметки «достигнута» нет. Место истории в очереди и в цикле на веху не влияет.

Caller owns the transaction.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, TypedDict

from sqlalchemy import select

from cod_doc.domain.entities import (
    EntityKind,
    MilestoneHorizon,
    StoryLinkKind,
    StoryRelation,
    TaskStatus,
    UserStoryStatus,
    canonical_task_status,
)
from cod_doc.domain.relations import EntityRef, RefKind
from cod_doc.infra.models import (
    ActivityEventModel,
    MilestoneModel,
    RelationModel,
    StoryLinkModel,
    TaskModel,
    UserStoryModel,
)
from cod_doc.services import activity_service, edge_set, entity_events

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.entity_ref import ResolvedRef

__all__ = [
    "MilestoneError",
    "MilestoneItemPayload",
    "MilestoneNotFoundError",
    "MilestonePayload",
    "create",
    "delete",
    "list_for_project",
    "update",
]

_REQUIRES: Final = "requires"
_INCLUDES: Final = "includes"
_SCOPE: Final = RefKind.MILESTONE.value
_KEY: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_ITEM_KINDS: Final = (RefKind.STORY, RefKind.PLAN_SECTION)
_HORIZON_ORDER: Final = {horizon.value: i for i, horizon in enumerate(MilestoneHorizon)}
_DONE: Final = TaskStatus.DONE.value


class MilestoneError(ValueError):
    """Запись вехи отвергнута: ключ, название или состав."""


class MilestoneNotFoundError(LookupError):
    pass


class MilestoneItemPayload(TypedDict):
    ref: str  # ``story:US-001`` | ``plan_section:<план>#<буква>``
    title: str
    required: bool
    done: bool
    #: Задачи истории или секции, без отменённых.
    tasks: list[str]


class MilestonePayload(TypedDict):
    key: str
    title: str
    horizon: MilestoneHorizon | str  # str — чужое значение из колонки
    description: str | None
    items: list[MilestoneItemPayload]
    #: Обязательных пунктов сделано и всего.
    done: int
    total: int
    #: Сделано всё обязательное; веха без обязательного не достигнута.
    reached: bool
    #: Когда доделали последнее обязательное; ``None`` — момент не записан.
    reached_at: str | None


class _Item(TypedDict):
    done: bool
    done_at: datetime | None
    tasks: list[str]


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


# --- чтение -------------------------------------------------------------------


def _story_tasks(
    session: Session, project_id: ProjectId, stories: Mapping[int, str]
) -> dict[int, set[int]]:
    """row_id истории → row_id её задач: ``story_link`` и ребро ``implemented_by``."""
    out: dict[int, set[int]] = defaultdict(set)
    links = (
        select(StoryLinkModel.story_id, TaskModel.row_id)
        .join(TaskModel, TaskModel.task_id == StoryLinkModel.to_ref)
        .where(
            TaskModel.project_id == project_id,
            StoryLinkModel.story_id.in_(stories),
            StoryLinkModel.to_kind == StoryLinkKind.TASK,
            StoryLinkModel.relation == StoryRelation.IMPLEMENTED_BY,
        )
    )
    edges = (
        select(UserStoryModel.row_id, TaskModel.row_id)
        .join(RelationModel, RelationModel.from_uid == UserStoryModel.uid)
        .join(TaskModel, TaskModel.uid == RelationModel.to_uid)
        .where(
            RelationModel.project_id == project_id,
            RelationModel.type == "implemented_by",
            UserStoryModel.row_id.in_(stories),
        )
    )
    for stmt in (links, edges):
        for story_row, task_row in session.execute(stmt).all():
            out[story_row].add(task_row)
    return out


def _delivered_at(
    session: Session, project_id: ProjectId, story_ids: Collection[str]
) -> dict[str, datetime]:
    """Последний переход истории в ``delivered`` по журналу."""
    rows = session.execute(
        select(ActivityEventModel.scope_id, ActivityEventModel.ts, ActivityEventModel.payload)
        .where(
            ActivityEventModel.project_id == project_id,
            ActivityEventModel.kind == "story.status_changed",
            ActivityEventModel.scope_id.in_(story_ids),
        )
        .order_by(ActivityEventModel.ts)
    )
    return {
        story_id: _utc(ts)
        for story_id, ts, payload in rows
        if story_id is not None
        and (payload or {}).get("new_status") == UserStoryStatus.DELIVERED.value
    }


def _items(
    session: Session, project_id: ProjectId, targets: Iterable[ResolvedRef]
) -> dict[str, _Item]:
    """uid пункта → сделан ли он, когда и какими задачами."""
    stories = {hit.row_id: hit for hit in targets if hit.kind is RefKind.STORY}
    sections = {hit.row_id: hit for hit in targets if hit.kind is RefKind.PLAN_SECTION}
    by_story = _story_tasks(session, project_id, {row: hit.key for row, hit in stories.items()})
    wanted = {row for rows in by_story.values() for row in rows}
    tasks: dict[int, tuple[str, str, datetime | None]] = {}
    by_section: dict[int, set[int]] = defaultdict(set)
    for row_id, task_id, status, completed_at, section_id in session.execute(
        select(
            TaskModel.row_id,
            TaskModel.task_id,
            TaskModel.status,
            TaskModel.completed_at,
            TaskModel.section_id,
        ).where(
            TaskModel.project_id == project_id,
            TaskModel.row_id.in_(wanted) | TaskModel.section_id.in_(sections),
        )
    ):
        state = canonical_task_status(status)
        if state == TaskStatus.CANCELLED.value:
            continue
        tasks[row_id] = (task_id, state, completed_at)
        by_section[section_id].add(row_id)

    status_of = {
        row: status
        for row, status in session.execute(
            select(UserStoryModel.row_id, UserStoryModel.status).where(
                UserStoryModel.row_id.in_(stories)
            )
        ).all()
    }
    delivered = _delivered_at(session, project_id, {hit.key for hit in stories.values()})
    out: dict[str, _Item] = {}
    for row, hit in stories.items():
        mine = [tasks[t] for t in by_story.get(row, ()) if t in tasks]
        done = status_of.get(row) == UserStoryStatus.DELIVERED
        out[hit.uid] = {
            "done": done,
            "done_at": delivered.get(hit.key) if done else None,
            "tasks": sorted(task_id for task_id, _status, _at in mine),
        }
    for row, hit in sections.items():
        mine = [tasks[t] for t in by_section.get(row, ())]
        done = bool(mine) and all(status == _DONE for _id, status, _at in mine)
        closed = [_utc(at) for _id, _status, at in mine if at is not None]
        out[hit.uid] = {
            "done": done,
            "done_at": max(closed) if done and len(closed) == len(mine) else None,
            "tasks": sorted(task_id for task_id, _status, _at in mine),
        }
    return out


def _payload(
    milestone: MilestoneModel,
    required: Sequence[ResolvedRef],
    optional: Sequence[ResolvedRef],
    items: Mapping[str, _Item],
) -> MilestonePayload:
    must = [items[hit.uid] for hit in required]
    reached = bool(must) and all(item["done"] for item in must)
    moments = [item["done_at"] for item in must if item["done_at"] is not None]
    known = reached and len(moments) == len(must)
    return {
        "key": milestone.key,
        "title": milestone.title,
        "horizon": milestone.horizon,
        "description": milestone.description,
        "items": [
            {
                "ref": str(edge_set.ref_of(hit)),
                "title": hit.title,
                "required": is_required,
                "done": items[hit.uid]["done"],
                "tasks": items[hit.uid]["tasks"],
            }
            for is_required, hits in ((True, required), (False, optional))
            for hit in hits
        ],
        "done": sum(item["done"] for item in must),
        "total": len(must),
        "reached": reached,
        "reached_at": max(moments).isoformat() if known else None,
    }


def _build(
    session: Session, project_id: ProjectId, milestones: Sequence[MilestoneModel]
) -> list[MilestonePayload]:
    uids = [m.uid for m in milestones if m.uid]
    required = edge_set.read(session, project_id, _REQUIRES, uids)
    optional = edge_set.read(session, project_id, _INCLUDES, uids)
    for uid, hits in optional.items():
        # Ребро можно поставить и через relate: обязательное сильнее.
        must = {hit.uid for hit in required.get(uid, [])}
        optional[uid] = [hit for hit in hits if hit.uid not in must]
    items = _items(
        session,
        project_id,
        [hit for sets in (required, optional) for hits in sets.values() for hit in hits],
    )
    return [
        _payload(m, required.get(m.uid or "", []), optional.get(m.uid or "", []), items)
        for m in milestones
    ]


def list_for_project(session: Session, project_id: ProjectId) -> list[MilestonePayload]:
    """Вехи по горизонтам — сейчас, дальше, потом, внутри — в порядке заведения."""
    milestones = list(
        session.scalars(
            select(MilestoneModel)
            .where(MilestoneModel.project_id == project_id)
            .order_by(MilestoneModel.created, MilestoneModel.row_id)
        )
    )
    milestones.sort(key=lambda m: _HORIZON_ORDER.get(str(m.horizon), len(_HORIZON_ORDER)))
    return _build(session, project_id, milestones)


# --- запись -------------------------------------------------------------------


def _require(session: Session, project_id: ProjectId, key: str) -> MilestoneModel:
    found = session.scalars(
        select(MilestoneModel).where(
            MilestoneModel.project_id == project_id, MilestoneModel.key == key
        )
    ).first()
    if found is None:
        raise MilestoneNotFoundError(f"веха {key!r} не найдена")
    return found


def _title(value: str) -> str:
    if not (title := value.strip()):
        raise MilestoneError("название вехи пустое: назовите результат")
    return title


def _log(
    session: Session, milestone: MilestoneModel, op: str, author: str, changes: Mapping[str, object]
) -> None:
    payload = {"key": milestone.key, **changes}
    activity_service.write_revision_and_emit_event(
        session,
        project_id=milestone.project_id,
        entity_kind=EntityKind.MILESTONE,
        entity_id=milestone.row_id,
        author=author,
        diff=json.dumps({"op": op, **payload}, ensure_ascii=False),
        reason=f"milestone.{op}",
        activity_kind=f"milestone.{op}",
        activity_scope_kind=_SCOPE,
        activity_scope_id=milestone.key,
        activity_payload=payload,
        activity_summary=f"Milestone {milestone.key} {op}",
    )


def _parse_items(
    session: Session,
    project_id: ProjectId,
    required: Iterable[str] | None,
    optional: Iterable[str] | None,
) -> tuple[list[EntityRef] | None, list[EntityRef] | None]:
    sets: list[list[EntityRef] | None] = []
    problems: list[str] = []
    for raws in (required, optional):
        if raws is None:
            sets.append(None)
            continue
        found, wrong = edge_set.parse_targets(session, project_id, raws, _ITEM_KINDS)
        sets.append(found)
        problems += wrong
    must, may = sets
    if both := set(must or ()).intersection(may or ()):
        listed = ", ".join(sorted(map(str, both)))
        problems.append(f"{listed}: или обязательное, или нет")
    if problems:
        raise MilestoneError("состав вехи: " + "; ".join(problems))
    return must, may


def _set_items(
    session: Session,
    milestone: MilestoneModel,
    must: list[EntityRef] | None,
    may: list[EntityRef] | None,
    author: str,
) -> None:
    """Названный пункт переходит в свой набор, из другого он уходит."""
    assert milestone.uid is not None
    uid = milestone.uid
    if must is None and may is None:
        return
    for type_name, wanted, other in ((_REQUIRES, must, may), (_INCLUDES, may, must)):
        if wanted is None:
            have = edge_set.read(session, milestone.project_id, type_name, [uid]).get(uid, [])
            moved = set(other or ())
            wanted = [ref for hit in have if (ref := edge_set.ref_of(hit)) not in moved]
        edge_set.replace(
            session,
            project_id=milestone.project_id,
            source=EntityRef(RefKind.MILESTONE, milestone.key),
            source_uid=uid,
            type_name=type_name,
            wanted=wanted,
            author=author,
        )


def create(
    session: Session,
    *,
    project_id: ProjectId,
    key: str,
    title: str,
    horizon: MilestoneHorizon,
    description: str | None = None,
    required: Iterable[str] = (),
    optional: Iterable[str] = (),
    author: str,
) -> MilestonePayload:
    """Завести веху. Пункты — ``US-001`` или ``plan_section:<план>#<буква>``."""
    if not _KEY.fullmatch(key):
        raise MilestoneError(f"ключ вехи {key!r}: 1–64 символа [a-z0-9-]")
    exists = select(MilestoneModel.row_id).where(
        MilestoneModel.project_id == project_id, MilestoneModel.key == key
    )
    if session.scalars(exists).first() is not None:
        raise MilestoneError(f"веха {key!r} уже есть")
    must, may = _parse_items(session, project_id, required, optional)
    milestone = MilestoneModel(
        project_id=project_id,
        key=key,
        title=_title(title),
        horizon=horizon,
        description=(description or "").strip() or None,
    )
    session.add(milestone)
    session.flush()
    _log(
        session,
        milestone,
        "created",
        author,
        {"title": milestone.title, "horizon": horizon.value, "description": milestone.description},
    )
    _set_items(session, milestone, must, may, author)
    return _build(session, project_id, [milestone])[0]


def update(
    session: Session,
    *,
    project_id: ProjectId,
    key: str,
    title: str | None = None,
    horizon: MilestoneHorizon | None = None,
    description: str | None = None,
    required: Iterable[str] | None = None,
    optional: Iterable[str] | None = None,
    author: str,
) -> MilestonePayload:
    """Поправить веху: ``None`` — не трогать, ``""`` у описания — стереть.

    ``required`` и ``optional`` задают наборы целиком; пункт, названный в одном,
    уходит из другого.
    """
    milestone = _require(session, project_id, key)
    must, may = _parse_items(session, project_id, required, optional)
    wanted: dict[str, object] = {}
    if title is not None:
        wanted["title"] = _title(title)
    if horizon is not None:
        wanted["horizon"] = horizon
    if description is not None:
        wanted["description"] = description.strip() or None
    changes = {name: value for name, value in wanted.items() if getattr(milestone, name) != value}
    if changes:
        for name, value in changes.items():
            setattr(milestone, name, value)
        milestone.last_updated = datetime.now(UTC)
        session.flush()
        _log(session, milestone, "updated", author, changes)
    _set_items(session, milestone, must, may, author)
    return _build(session, project_id, [milestone])[0]


def delete(session: Session, *, project_id: ProjectId, key: str, author: str) -> None:
    """Удалить веху вместе с её составом; истории и секции остаются."""
    milestone = _require(session, project_id, key)
    entity_events.publish_deleted(
        session, project_id, RefKind.MILESTONE, milestone.uid, key=key, author=author
    )
    _log(session, milestone, "deleted", author, {"title": milestone.title})
    session.delete(milestone)
    session.flush()
