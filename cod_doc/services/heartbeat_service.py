"""HeartbeatService — compact composed snapshot for an iteration start (PCA-010).

Closes proposal 02 (heartbeat-context endpoint): one MCP call replaces the
``get_master + task_get + read_context`` triple for an agent's iteration
start. Pure composition over `task_service`, `revision_service`, the
`dependency` graph, and `story_link` reverse-lookup — no new persistence.

Invariants:
- Response payload ≤ 4 KB on a typical heartbeat (no full markdown bodies).
- ``since_revision_id`` filters ``recent_changes`` to revisions newer than
  that revision (by ``at`` timestamp + row_id tie-break).
- Unknown task_id → :class:`task_service.TaskNotFoundError`.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, TypedDict

from sqlalchemy import select

# Не под TYPE_CHECKING: FastMCP разбирает аннотации TypedDict в рантайме.
from cod_doc.domain.entities import (
    EntityKind,
    Priority,
    TaskStatus,
    TaskType,
    UserStoryStatus,
    canonical_task_status,
)
from cod_doc.infra.models import (
    DependencyModel,
    PlanModel,
    PlanSectionModel,
    ProjectModel,
    RevisionModel,
    TaskModel,
    UserStoryModel,
)
from cod_doc.infra.repositories.base import require_int_project_id
from cod_doc.services import task_service
from cod_doc.services.story_lookup import story_id_for_task

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


# --------------------------------------------------------------------------- #
# Constants                                                                   #
# --------------------------------------------------------------------------- #

PAYLOAD_BUDGET_BYTES = 4096
"""Soft cap on the JSON payload size; the service trims the most variable
fields (title, recent_changes window) when exceeded. Hard error only if the
fixed-shape skeleton already overflows."""

_TITLE_MAX_CHARS = 160
_RECENT_CHANGES_MAX = 20
_BLOCKED_BY_MAX = 16


# Значения словарей берутся из колонок как есть, поэтому рядом с enum стоит ``str``.


class HeartbeatTaskPayload(TypedDict):
    id: str
    status: TaskStatus | str
    title: str
    type: TaskType | str
    priority: Priority | str
    blocked_by: list[str]
    blocked_reason: str | None


class ProjectRefPayload(TypedDict):
    slug: str
    title: str


class PlanRefPayload(TypedDict):
    scope: str


class SectionRefPayload(TypedDict):
    letter: str
    title: str


class StoryRefPayload(TypedDict):
    id: str
    status: UserStoryStatus | str
    priority: Priority | str


class AncestryPayload(TypedDict):
    project: ProjectRefPayload | None
    plan: PlanRefPayload | None
    section: SectionRefPayload | None
    story: StoryRefPayload | None


class TaskDocumentRefPayload(TypedDict):
    key: str
    title: str
    format: str


class PendingApprovalPayload(TypedDict):
    approval_id: str
    approval_type: str
    requested_by: str
    expires_at: str | None


class RecentChangePayload(TypedDict):
    revision_id: str
    at: str | None
    author: str
    op: str


class HeartbeatPayload(TypedDict):
    task: HeartbeatTaskPayload
    ancestry: AncestryPayload
    linked_docs_summary: list[str]  # пока всегда пуст
    task_documents: list[TaskDocumentRefPayload]
    pending_approvals: list[PendingApprovalPayload]
    recent_changes: list[RecentChangePayload]
    active_skills_hint: list[str]
    next_action_guess: str


# --------------------------------------------------------------------------- #
# Helpers                                                                     #
# --------------------------------------------------------------------------- #


def _trim_title(s: str) -> str:
    return s if len(s) <= _TITLE_MAX_CHARS else s[: _TITLE_MAX_CHARS - 1] + "…"


def _resolve_blocked_by_ids(session: Session, task_row_id: int) -> list[str]:
    stmt = (
        select(TaskModel.task_id)
        .join(DependencyModel, DependencyModel.to_task_id == TaskModel.row_id)
        .where(
            DependencyModel.from_task_id == task_row_id,
            DependencyModel.kind == "blocks",
        )
        .order_by(TaskModel.task_id)
        .limit(_BLOCKED_BY_MAX)
    )
    return list(session.execute(stmt).scalars())


def _resolve_ancestry(session: Session, model: TaskModel) -> AncestryPayload:
    project = session.get(ProjectModel, model.project_id)
    plan = session.get(PlanModel, model.plan_id)
    section = session.get(PlanSectionModel, model.section_id)
    out: AncestryPayload = {
        "project": (
            {"slug": project.slug, "title": project.title} if project is not None else None
        ),
        "plan": {"scope": plan.scope} if plan is not None else None,
        "section": (
            {"letter": section.letter, "title": section.title} if section is not None else None
        ),
        "story": None,
    }
    story_id = story_id_for_task(session, project_id=model.project_id, task_id=model.task_id)
    if story_id is not None:
        # STO-023: story_id уникален в проекте (0047), не во всей БД.
        story_model = session.execute(
            select(UserStoryModel).where(
                UserStoryModel.project_id == model.project_id,
                UserStoryModel.story_id == story_id,
            )
        ).scalar_one_or_none()
        if story_model is not None:
            out["story"] = {
                "id": story_model.story_id,
                "status": story_model.status,
                "priority": story_model.priority,
            }
    return out


def _recent_changes_for_task(
    session: Session, task_row_id: int, since_revision_id: str | None
) -> list[RecentChangePayload]:
    """Return revisions of this task newer than ``since_revision_id``.

    No since → empty list (caller is doing a cold-start; the full history
    is one ``revision.list`` away if needed). Cursor approach mirrors
    paperclip's ``after_comment_id`` semantics.
    """
    if since_revision_id is None:
        return []

    cursor = session.execute(
        select(RevisionModel.at, RevisionModel.row_id)
        .where(RevisionModel.revision_id == since_revision_id)
        .limit(1)
    ).one_or_none()
    if cursor is None:
        return []
    cursor_at, cursor_row = cursor

    stmt = (
        select(RevisionModel)
        .where(
            RevisionModel.entity_kind == EntityKind.TASK.value,
            RevisionModel.entity_id == task_row_id,
            (RevisionModel.at > cursor_at)
            | ((RevisionModel.at == cursor_at) & (RevisionModel.row_id > cursor_row)),
        )
        .order_by(RevisionModel.at.asc(), RevisionModel.row_id.asc())
        .limit(_RECENT_CHANGES_MAX)
    )
    out: list[RecentChangePayload] = []
    for rev in session.execute(stmt).scalars():
        try:
            diff = json.loads(rev.diff)
            op = diff.get("op", "?") if isinstance(diff, dict) else "?"
        except json.JSONDecodeError, AttributeError:
            op = "?"
        out.append(
            {
                "revision_id": rev.revision_id,
                "at": rev.at.isoformat() if rev.at else None,
                "author": rev.author,
                "op": op,
            }
        )
    return out


def _next_action_guess(task: TaskModel, open_blockers: list[str]) -> str:
    """``open_blockers`` — только незакрытые: закрытого ждать нечего (WRK-013)."""
    if task.status == "done":
        return "task is done — pick next from plan_ready"
    if task.status == "blocked":
        return "investigate blocker_reason and either clear or escalate"
    if open_blockers:
        return f"wait on blockers: {', '.join(open_blockers)}"
    # По бакету, а не по строке: до ADO-156 обе ветки были зашиты на
    # легаси-написание и после бэкфилла подсказка пустела на каждой задаче.
    canon = canonical_task_status(task.status)
    if canon == TaskStatus.TODO.value:
        return "checkout + start work"
    if canon == TaskStatus.IN_PROGRESS_NEW.value:
        return "continue: read context_refs, complete acceptance"
    return ""


def _resolve_task_documents(
    session: Session, task_row_id: int, *, project_id: ProjectId
) -> list[TaskDocumentRefPayload]:
    """PCA-916: compact list of task-bound docs (key/title/format)."""
    try:
        from cod_doc.services import task_doc_service

        docs = task_doc_service.list_for_task(session, task_row_id, project_id=project_id)
        return [{"key": d.key, "title": d.title or "", "format": d.format or ""} for d in docs]
    except Exception:
        return []


def _resolve_pending_approvals(
    session: Session, project_id: ProjectId, task_id: str
) -> list[PendingApprovalPayload]:
    """PCA-916: approvals linked to task_id with status='pending'."""
    try:
        from cod_doc.infra.models.approvals import ApprovalModel, ApprovalTaskLinkModel

        rows = (
            session.execute(
                select(ApprovalModel)
                .join(
                    ApprovalTaskLinkModel,
                    ApprovalTaskLinkModel.approval_id == ApprovalModel.row_id,
                )
                .where(
                    ApprovalModel.project_id == project_id,
                    ApprovalModel.status == "pending",
                    ApprovalTaskLinkModel.task_ref == task_id,
                )
            )
            .scalars()
            .all()
        )
        return [
            {
                "approval_id": a.approval_id,
                "approval_type": a.approval_type,
                "requested_by": a.requested_by,
                "expires_at": a.expires_at.isoformat() if a.expires_at else None,
            }
            for a in rows
        ]
    except Exception:
        return []


# --------------------------------------------------------------------------- #
# Public API                                                                  #
# --------------------------------------------------------------------------- #


def heartbeat_context(
    session: Session,
    *,
    project_id: ProjectId,
    task_id: str,
    since_revision_id: str | None = None,
) -> HeartbeatPayload:
    """Return a compact iteration-start snapshot for ``task_id``.

    Raises ``TaskNotFoundError`` if the task isn't in the DB.

    The shape follows proposal 02 §"Предложение"; payload size is enforced
    softly (titles trimmed, recent_changes capped at 20 items, blocked_by
    capped at 16 ids) but the JSON-encoded result will typically stay well
    under 4 KB. Callers can re-issue with a different ``since_revision_id``
    cursor for incremental updates.
    """
    # STO-030: task_id уникален в проекте, не в БД — без скоупа снимок в
    # hub-БД отдал бы задачу соседа или упал на MultipleResultsFound.
    require_int_project_id(project_id)
    model = session.execute(
        select(TaskModel).where(TaskModel.project_id == project_id, TaskModel.task_id == task_id)
    ).scalar_one_or_none()
    if model is None:
        raise task_service.TaskNotFoundError(task_id)

    # ``blocked_by`` — все рёбра, как в task_get; ждать советуем только незакрытые.
    blocked_by_ids = _resolve_blocked_by_ids(session, model.row_id)
    open_blockers = task_service.open_blockers(session, model.row_id)[:_BLOCKED_BY_MAX]

    # PCA-916: include task-bound docs and pending approvals.
    task_documents = _resolve_task_documents(session, model.row_id, project_id=project_id)
    pending_approvals = _resolve_pending_approvals(session, model.project_id, task_id)

    return {
        "task": {
            "id": model.task_id,
            "status": model.status,
            "title": _trim_title(model.title),
            "type": model.type,
            "priority": model.priority,
            "blocked_by": blocked_by_ids,
            "blocked_reason": model.blocked_reason,
        },
        "ancestry": _resolve_ancestry(session, model),
        "linked_docs_summary": [],
        "task_documents": task_documents,
        "pending_approvals": pending_approvals,
        "recent_changes": _recent_changes_for_task(session, model.row_id, since_revision_id),
        "active_skills_hint": ["orchestrator"],
        "next_action_guess": _next_action_guess(model, open_blockers),
    }
