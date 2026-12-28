"""ADO-037: адаптер legacy `/api/projects/{name}/tasks` поверх task_service.

Finding C3 контракт-аудита ADO-034: эндпоинты писали через YAML-путь
(`core/project.py`) — RuntimeError на мигрированных проектах, без Revision /
activity / статус-машины. Здесь — перевод legacy HTTP-контракта
(int-priority, status "pending"/"in-progress") на DB-сервисы. Решение
«перевести, не удалять» зафиксировано в task-doc 'design' ADO-037.

Legacy `/api/*` остаётся замороженным для новых фич (см. api/v1/__init__.py) —
этот модуль только поддерживает существующий контракт.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from sqlalchemy.exc import IntegrityError

from cod_doc.domain.entities import Priority, Task, TaskStatus
from cod_doc.services import plan_service

if TYPE_CHECKING:
    from fastapi import Request
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

# Legacy-задачи не знают про планы — складываем их в служебный план проекта.
LEGACY_PLAN_SCOPE = "legacy-rest-api"
LEGACY_SECTION_LETTER = "A"
LEGACY_SECTION_TITLE = "Legacy REST"
LEGACY_ID_PREFIX = "LEG"
LEGACY_AUTHOR = "api-legacy"


def request_author(request: Request) -> str:
    """Кого пропустил гейт (``api/legacy_gate.py``); локально, без хранилища, — ``api-legacy``."""
    identity = getattr(request.state, "web_identity", None)
    return f"{identity.kind}:{identity.handle}" if identity is not None else LEGACY_AUTHOR


_PRIORITY_TO_INT = {
    Priority.CRITICAL: 1,
    Priority.HIGH: 3,
    Priority.MEDIUM: 5,
    Priority.LOW: 7,
}

# Границы legacy int-шкалы 1..9 → 4-значный enum.
_CRITICAL_MAX = 2
_HIGH_MAX = 4
_MEDIUM_MAX = 6

# Обратная совместимость строк статуса: legacy-клиенты ждут "pending" и
# "in-progress" (core/project.py TaskStatus), а не канонику proposal 08.
_STATUS_TO_LEGACY = {"todo": "pending", "in_progress": "in-progress"}


def priority_from_int(value: int) -> Priority:
    """Legacy priority — int 1..9 (1 = выше всех); в БД — 4-значный enum."""
    if value <= _CRITICAL_MAX:
        return Priority.CRITICAL
    if value <= _HIGH_MAX:
        return Priority.HIGH
    if value <= _MEDIUM_MAX:
        return Priority.MEDIUM
    return Priority.LOW


def priority_to_int(priority: Priority) -> int:
    return _PRIORITY_TO_INT[priority]


def status_to_legacy(status: TaskStatus) -> str:
    return _STATUS_TO_LEGACY.get(str(status), str(status))


class LegacyTaskPayload(TypedDict):
    """Ключи `core/project.py::Task.to_dict`."""

    id: str
    title: str
    description: str
    priority: int
    status: str
    created: str | None
    updated: str | None
    result: str | None
    context_refs: list[str]
    blocked_by: list[str]
    affects_files: list[str]
    acceptance: str | None
    story_id: str | None


def to_legacy_dict(task: Task) -> LegacyTaskPayload:
    """Ключи `core/project.py::Task.to_dict` — HTTP-контракт не меняется."""
    return {
        "id": task.task_id,
        "title": task.title,
        "description": task.description or "",
        "priority": priority_to_int(task.priority),
        "status": status_to_legacy(task.status),
        "created": task.created.isoformat() if task.created else None,
        "updated": task.last_updated.isoformat() if task.last_updated else None,
        "result": None,
        "context_refs": [],
        "blocked_by": [],
        "affects_files": [],
        "acceptance": task.acceptance,
        "story_id": None,  # story живёт в story_link, не в domain Task
    }


def ensure_legacy_plan(session: Session, project_id: ProjectId) -> tuple[int, int]:
    """Лениво создаёт служебный план/секцию для legacy-задач проекта.

    Возвращает (plan_id, section_id). Scope уникален в пределах проекта
    (STO-018, миграция 0047), поэтому повторные вызовы идемпотентны.

    Запись идёт через ``plan_service`` и оставляет ревизию и activity event
    (ADO-040, RFC 26 §5.1) с ``author='api-legacy'``; слаг новой секции —
    конвенционный, его генерирует сервис. Существующие plan/plan_section не
    трогаются.
    """
    # Два параллельных запроса могут оба не найти план и оба его создать:
    # второй упрётся в уникальный (project_id, scope) — пред-проверкой сервиса
    # (PlanAlreadyExistsError) или уникальным индексом (IntegrityError), смотря
    # по тому, когда первый закоммитил. Создание идёт в savepoint, и разбор
    # повторяется уже с планом, который вставил первый.
    for attempt in range(2):
        before = _legacy_footprint(session, project_id)
        try:
            with session.begin_nested():
                return _ensure_legacy_plan_once(session, project_id)
        except (
            IntegrityError,
            plan_service.PlanAlreadyExistsError,
            plan_service.SectionAlreadyExistsError,
        ):
            if attempt or _legacy_footprint(session, project_id) == before:
                raise
    raise AssertionError("unreachable")


def _legacy_footprint(session: Session, project_id: ProjectId) -> tuple[bool, int]:
    """Что из legacy-плана проекта уже есть в БД: план? сколько у него секций.

    scope уникален в проекте (0047), так что гонку проигрывают только со
    своим же проектом — чужой план тот же scope больше не занимает.
    """
    return (
        plan_service.get_by_scope(session, LEGACY_PLAN_SCOPE, project_id=project_id) is not None,
        plan_service.section_count_in_scopes(session, [LEGACY_PLAN_SCOPE], project_id),
    )


def _ensure_legacy_plan_once(session: Session, project_id: ProjectId) -> tuple[int, int]:
    scope = LEGACY_PLAN_SCOPE
    plan = plan_service.get_by_scope(session, scope, project_id=project_id)
    if plan is None:
        plan = plan_service.create_plan(
            session,
            project_id=project_id,
            scope=scope,
            principle="from-legacy-api",
            author=LEGACY_AUTHOR,
            reason=None,
        )
    assert plan.row_id is not None

    sections = plan_service.list_sections(session, plan.row_id, project_id=project_id)
    if sections:
        assert sections[0].row_id is not None
        return plan.row_id, sections[0].row_id

    section = plan_service.create_section(
        session,
        project_id=project_id,
        plan_scope=scope,
        letter=LEGACY_SECTION_LETTER,
        title=LEGACY_SECTION_TITLE,
        position=0,
        author=LEGACY_AUTHOR,
    )
    assert section.row_id is not None
    return plan.row_id, section.row_id
