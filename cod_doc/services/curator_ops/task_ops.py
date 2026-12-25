"""Операции CURATOR_OPS над задачами (сервис-владелец — ``task_service``).

Ассистенту недоступны статус, исполнитель, приоритет и checkout: задача
рождается ``todo``, правятся только ``description`` и ``acceptance``.
Сервисной функции ``task_update`` нет — операция зовёт ``update_description`` /
``update_acceptance`` под одной проверкой устаревания (её делает ``resolve``
до apply). Ребро зависимости — отдельная операция: ``relate`` отклоняет
``blocked_by`` до REL-017.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NotRequired, TypedDict

from sqlalchemy import select

from cod_doc.domain.entities import EntityKind, Priority, TaskType
from cod_doc.domain.json_types import JsonValue  # noqa: TC001 — pydantic читает в рантайме
from cod_doc.infra.models import DependencyModel
from cod_doc.services import plan_service, revision_service, story_service, task_service

from ._base import (
    ApplyContext,
    CuratorOp,
    CuratorOpError,
    Op,
    Params,
    enum_arg,
    field_diff,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.entities import Task
    from cod_doc.domain.ids import ProjectId

#: Стандарт заголовка задачи: короткая строка, не абзац.
MAX_TITLE_CHARS = 80
_TEXTS = {"description": "описание задачи", "acceptance": "критерии приёмки"}
_TEXT_FIELDS = tuple(_TEXTS)
_SERVICE_ERRORS = (
    plan_service.PlanNotFoundError,
    task_service.TaskNotFoundError,
    task_service.DuplicateTaskError,
    task_service.DependencyCycleError,
    ValueError,  # в том числе ValidationError
)


class _NoSubject(TypedDict):
    """Головы у операции нет — ``head`` не читает ни одного аргумента."""


class TaskCreateArgs(TypedDict):
    plan_scope: JsonValue
    section_letter: JsonValue
    title: JsonValue
    type: JsonValue
    priority: JsonValue
    description: NotRequired[JsonValue]
    acceptance: NotRequired[JsonValue]
    affects_files: NotRequired[JsonValue]
    blocked_by: NotRequired[JsonValue]
    story_id: NotRequired[JsonValue]


class TaskSubject(TypedDict):
    task_id: JsonValue


class TaskUpdateArgs(TaskSubject):
    description: NotRequired[JsonValue]
    acceptance: NotRequired[JsonValue]


class DependencyArgs(TaskSubject):
    blocker_task_id: JsonValue
    note: JsonValue


class _CreateTaskFields(TypedDict):
    """Именованные аргументы ``task_service.create``."""

    plan_id: int
    section_id: int
    title: str
    type: TaskType
    priority: Priority
    description: str | None
    acceptance: str | None
    affected_files: list[str]
    blocked_by: list[str]
    story_id: str | None


class TaskIdResult(TypedDict):
    task_id: str | None


class TaskChangedResult(TypedDict):
    task_id: str
    changed: list[str]


class DependencyResult(TypedDict):
    task_id: str
    blocker_task_id: str
    op: str | None


def _task(session: Session, project_id: ProjectId, task_id: object) -> Task:
    found = task_service.get(session, str(task_id), project_id=project_id)
    if found is None or found.row_id is None:
        raise CuratorOpError(f"задачи {task_id!r} нет")
    return found


def _str_list(value: object, key: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise CuratorOpError(f"{key} — список строк")
    return value


def _opt_text(value: object, key: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise CuratorOpError(f"{key} — строка")
    return value


# --------------------------------------------------------------------- #
# task_create — задача в todo, в секции плана                            #
# --------------------------------------------------------------------- #


def _no_head(session: Session, project_id: ProjectId, args: _NoSubject) -> str | None:
    return None


def _create_plan(
    session: Session, project_id: ProjectId, args: TaskCreateArgs
) -> _CreateTaskFields:
    title = args["title"]
    if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE_CHARS:
        raise CuratorOpError(f"title — непустая строка до {MAX_TITLE_CHARS} символов")
    try:
        kind, priority = enum_arg(TaskType, args["type"]), enum_arg(Priority, args["priority"])
        plan_id = plan_service.require_plan_in_project(session, project_id, str(args["plan_scope"]))
    except ValueError as exc:
        raise CuratorOpError(str(exc)) from None
    except plan_service.PlanNotFoundError as exc:
        raise CuratorOpError(str(exc)) from None
    section = plan_service.get_section_by_letter(
        session, plan_id, str(args["section_letter"]), project_id=project_id
    )
    if section is None or section.row_id is None:
        letters = ", ".join(
            s.letter for s in plan_service.list_sections(session, plan_id, project_id=project_id)
        )
        raise CuratorOpError(
            f"секции {args['section_letter']!r} нет в плане; доступны: {letters or '(нет)'}"
        )
    if (twin := task_service.find_duplicate_by_title(session, project_id, title)) is not None:
        raise CuratorOpError(f"задача с таким заголовком уже есть: {twin.task_id}")
    blocked_by = _str_list(args.get("blocked_by", []), "blocked_by")
    for blocker in blocked_by:
        _task(session, project_id, blocker)
    story_id = _opt_text(args.get("story_id"), "story_id")
    if story_id is not None and story_service.get(session, story_id, project_id=project_id) is None:
        raise CuratorOpError(f"истории {story_id!r} нет")
    return {
        "plan_id": plan_id,
        "section_id": section.row_id,
        "title": title,
        "type": kind,
        "priority": priority,
        "description": _opt_text(args.get("description"), "description"),
        "acceptance": _opt_text(args.get("acceptance"), "acceptance"),
        "affected_files": _str_list(args.get("affects_files", []), "affects_files"),
        "blocked_by": blocked_by,
        "story_id": story_id,
    }


def _task_create_preview(session: Session, project_id: ProjectId, args: TaskCreateArgs) -> str:
    _create_plan(session, project_id, args)
    lines = [
        f"+ task (todo): {args['title']}",
        f"+ plan: {args['plan_scope']}",
        f"+ section: {args['section_letter']}",
        f"+ type: {args['type']}",
        f"+ priority: {args['priority']}",
    ]
    for key in (*_TEXT_FIELDS, "story_id"):
        if value := args.get(key):
            lines += [f"+ {key}:", *(f"+   {line}" for line in str(value).splitlines())]
    for key in ("affects_files", "blocked_by"):
        lines += [f"+ {key}: {item}" for item in _str_list(args.get(key, []), key)]
    return "\n".join(lines) + "\n"


def _task_create_apply(
    session: Session, project_id: ProjectId, args: TaskCreateArgs, author: str, ctx: ApplyContext
) -> TaskIdResult:
    plan = _create_plan(session, project_id, args)
    try:
        created = task_service.create(
            session,
            project_id=project_id,
            author=author,
            reason=ctx.reason("task_create", str(args["title"])),
            allow_duplicate=False,
            **plan,
        )
    except _SERVICE_ERRORS as exc:
        raise CuratorOpError(str(exc)) from None
    return {"task_id": created.task_id}


# --------------------------------------------------------------------- #
# task_update — description и/или acceptance                             #
# --------------------------------------------------------------------- #


def _task_head(session: Session, project_id: ProjectId, args: TaskSubject) -> str | None:
    found = _task(session, project_id, args["task_id"])
    assert found.row_id is not None
    return revision_service.head_for_entity(
        session, EntityKind.TASK, found.row_id, project_id=project_id
    )


def _update_changes(
    session: Session, project_id: ProjectId, args: TaskUpdateArgs
) -> tuple[Task, dict[str, str]]:
    found = _task(session, project_id, args["task_id"])
    changes: dict[str, str] = {}
    for field in _TEXT_FIELDS:
        if field not in args:
            continue
        new = _opt_text(args.get(field), field)
        if new is None:
            raise CuratorOpError(f"{field} — строка")
        if new != (getattr(found, field) or ""):
            changes[field] = new
    if not changes:
        raise CuratorOpError(f"{found.task_id}: нет изменений")
    return found, changes


def _task_update_preview(session: Session, project_id: ProjectId, args: TaskUpdateArgs) -> str:
    found, changes = _update_changes(session, project_id, args)
    return "\n".join(
        field_diff(f"{found.task_id}.{f}", getattr(found, f), new) for f, new in changes.items()
    )


def _task_update_apply(
    session: Session, project_id: ProjectId, args: TaskUpdateArgs, author: str, ctx: ApplyContext
) -> TaskChangedResult:
    found, changes = _update_changes(session, project_id, args)
    assert found.task_id is not None
    reason = ctx.reason("task_update", found.task_id)
    try:
        if "description" in changes:
            task_service.update_description(
                session,
                project_id=project_id,
                task_id=found.task_id,
                new_description=changes["description"],
                author=author,
                reason=reason,
            )
        if "acceptance" in changes:
            task_service.update_acceptance(
                session,
                project_id=project_id,
                task_id=found.task_id,
                new_acceptance=changes["acceptance"],
                author=author,
                reason=reason,
            )
    except _SERVICE_ERRORS as exc:
        raise CuratorOpError(str(exc)) from None
    return {"task_id": found.task_id, "changed": [f for f in _TEXT_FIELDS if f in changes]}


# --------------------------------------------------------------------- #
# task_add_dependency — ребро «задача заблокирована блокером»            #
# --------------------------------------------------------------------- #


def _dependency_pair(
    session: Session, project_id: ProjectId, args: DependencyArgs
) -> tuple[Task, Task, str]:
    note = args["note"]
    if not isinstance(note, str) or not note.strip():
        raise CuratorOpError("note обязателен: ребро несёт мотивацию")
    note = note.strip()
    task = _task(session, project_id, args["task_id"])
    blocker = _task(session, project_id, args["blocker_task_id"])
    if task.row_id == blocker.row_id:
        raise CuratorOpError("задача не может блокировать саму себя")
    assert blocker.task_id is not None
    # Пробный вызов сервиса запрещён (он пишет), поэтому достижимость — по цепочке блокера.
    if any(
        entry.task_id == task.task_id
        for entry in plan_service.forward_chain(session, blocker.task_id, project_id=project_id)
    ):
        raise CuratorOpError(f"ребро замкнёт цикл: {blocker.task_id} уже зависит от {task.task_id}")
    edge_note = session.execute(
        select(DependencyModel.note).where(
            DependencyModel.from_task_id == task.row_id,
            DependencyModel.to_task_id == blocker.row_id,
            DependencyModel.kind == "blocks",
        )
    ).scalar_one_or_none()
    if edge_note == note:
        raise CuratorOpError(f"{task.task_id} → {blocker.task_id}: ребро уже есть, нет изменений")
    return task, blocker, note


def _dependency_preview(session: Session, project_id: ProjectId, args: DependencyArgs) -> str:
    task, blocker, note = _dependency_pair(session, project_id, args)
    return f"+ {task.task_id} blocked_by {blocker.task_id}: {note}\n"


def _dependency_apply(
    session: Session, project_id: ProjectId, args: DependencyArgs, author: str, ctx: ApplyContext
) -> DependencyResult:
    task, blocker, note = _dependency_pair(session, project_id, args)
    assert task.task_id is not None and blocker.task_id is not None
    try:
        change = task_service.add_dependency(
            session,
            project_id=project_id,
            task_id=task.task_id,
            blocker_task_id=blocker.task_id,
            note=note,
            author=author,
            reason=ctx.reason("task_add_dependency", f"{task.task_id}→{blocker.task_id}"),
        )
    except _SERVICE_ERRORS as exc:
        raise CuratorOpError(str(exc)) from None
    return {"task_id": task.task_id, "blocker_task_id": blocker.task_id, "op": change.op}


OPS: dict[str, CuratorOp] = {
    "task_create": Op(
        head_args=_NoSubject,
        args=TaskCreateArgs,
        head_fn=_no_head,
        apply_fn=_task_create_apply,
        preview_fn=_task_create_preview,
        head_kind="none",
        params=Params(
            {
                "plan_scope": "scope плана",
                "section_letter": "буква секции плана",
                "title": "заголовок задачи",
                "type": " | ".join(t.value for t in TaskType),
                "priority": " | ".join(p.value for p in Priority),
            },
            {
                **_TEXTS,
                "affects_files": "затрагиваемые файлы: список строк",
                "blocked_by": "id блокирующих задач: список",
                "story_id": "id истории",
            },
        ),
    ),
    "task_update": Op(
        head_args=TaskSubject,
        args=TaskUpdateArgs,
        head_fn=_task_head,
        apply_fn=_task_update_apply,
        preview_fn=_task_update_preview,
        head_kind="revision",
        params=Params({"task_id": "id задачи"}, _TEXTS),
        subject_keys=("task_id",),
    ),
    "task_add_dependency": Op(
        head_args=TaskSubject,
        args=DependencyArgs,
        head_fn=_task_head,
        apply_fn=_dependency_apply,
        preview_fn=_dependency_preview,
        head_kind="revision",
        params=Params(
            {
                "task_id": "id зависимой задачи",
                "blocker_task_id": "id блокирующей задачи",
                "note": "почему зависит",
            },
            {},
        ),
        subject_keys=("task_id", "blocker_task_id"),
    ),
}
