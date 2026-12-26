"""MCP tools: task.* — DB-backed task operations (COD-032)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Annotated, Literal, NotRequired, TypedDict

from pydantic import BaseModel

from cod_doc.domain.entities import (
    AFFECTS_FILES_MODES,
    Priority,
    TaskStatus,
    TaskType,
    actor_kind_for_author,
)
from cod_doc.mcp.tools._db import require_project_id, session_factory, task_to_dict
from cod_doc.mcp.tools._params import EMPTY_IS_NONE, one_of
from cod_doc.services.heartbeat_service import HeartbeatPayload
from cod_doc.services.serializers import TaskPayload
from cod_doc.services.task_service import (
    DependencyOp,
    DependencyWarningPayload,
    TaskSummary,
)

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

logger = logging.getLogger(__name__)


class _TaskSpec(BaseModel):
    """Элемент ``task_create_many``; лишние ключи агента игнорируются."""

    title: str
    type: str = TaskType.FEATURE  # str: чужое значение отвергает ``TaskType(...)``
    priority: str = Priority.MEDIUM
    task_id: str | None = None
    id_prefix: str | None = None
    description: str | None = None
    acceptance: str | None = None
    affects_files: list[str] | None = None
    blocked_by: list[str] | None = None
    story_id: str | None = None
    module: str | None = None
    reason: str | None = None
    allow_duplicate: bool | None = None  # агент шлёт null и в необязательных полях


# Тул, чей ответ несёт необязательный ключ верхнего уровня (``dry_run``, ``warnings``),
# отдаёт ``dict[str, object]``: FastMCP дописал бы отсутствующий ключ как null и
# сам же отверг бы ответ по своей схеме.


class ReadyTaskPayload(TaskPayload):
    skipped_foreign: int


class TaskListPayload(TypedDict):
    items: list[TaskPayload]
    total: int
    limit: int
    offset: int


class TaskDependencyPayload(TaskPayload):
    op: DependencyOp | None
    warnings: list[DependencyWarningPayload]


class TaskBatchError(TypedDict):
    index: int | None
    title: object  # как прислал агент
    message: str
    code: Literal["conflict", "duplicate", "validation", "internal"]
    next_free_id: NotRequired[str]


class TaskBatchPayload(TypedDict):
    created: list[TaskPayload]
    errors: list[TaskBatchError]
    committed: bool


def _link_addressed_questions(
    session: Session, project_id: ProjectId, task_id: str, question_ids: list[str], author: str
) -> list[str]:
    """OQM-005: ``addressed_by`` из вопросов на только что созданную задачу."""
    from cod_doc.domain.entities import QuestionLinkKind, QuestionRelation
    from cod_doc.services import question_service
    from cod_doc.services.question_service import QuestionNotFoundError

    for qid in question_ids:
        try:
            question_service.link(
                session,
                project_id=project_id,
                question_id=qid,
                to_kind=QuestionLinkKind.TASK,
                to_ref=task_id,
                relation=QuestionRelation.ADDRESSED_BY,
                author=author,
            )
        except QuestionNotFoundError as exc:
            raise ValueError(f"addresses: question {qid!r} not found") from exc
    return list(question_ids)


def register(mcp: FastMCP) -> None:
    """Register task.* tools on the given FastMCP instance."""

    @mcp.tool(name="task_next_ready")
    def task_next_ready(
        project: str,
        plan_scope: str | None = None,
        local_only: bool = True,
    ) -> ReadyTaskPayload | None:
        """Cycle-4: return the **ready** task at the top of the project queue, or ``None``.

        Order is that of ``roadmap_get``: place in the queue (``queue_list``),
        section, priority, task_id; a ready task that blocks work higher in
        the queue comes at that higher place. ``critical`` does not jump the
        queue — move urgent work up with ``queue_move``. A dependency cycle
        only switches the lifting off.

        Drop-in replacement for legacy ``next_pending_task`` with a
        semantically correct name (the legacy name is misleading — it
        returns *ready* tasks, not just *pending* ones).

        A task is *ready* when:
        - status is ``pending`` / ``todo``,
        - all ``blocked_by`` dependencies are ``done``,
        - it is not currently locked via ``task_checkout``.

        ``plan_scope`` (optional) restricts to a single plan, in the same order.

        ``local_only`` (default True, RFC 27 F13): a task whose
        ``affects_files`` are ALL absolute paths outside the project's
        ``root_path`` is *foreign* and is skipped. The returned dict
        carries ``skipped_foreign`` — the count of foreign tasks filtered
        project-wide (before the plan_scope/lock filters). With
        ``local_only=True`` a ``None`` result may hide foreign tasks;
        pass ``local_only=False`` to see them.

        Use this as the input to ``task_checkout``. Returns ``None`` when
        the ready-set is empty (or ``plan_scope`` names no plan of the
        project). A project missing from the DB raises ``ValueError`` with
        the ``cod-doc project add`` hint, like every other task tool.
        """
        from sqlalchemy import select as _select

        from cod_doc.infra.db import transactional
        from cod_doc.infra.models import TaskModel
        from cod_doc.services.ready_service import ready_batch_for_project

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)

            batch = ready_batch_for_project(session, project_id, local_only=local_only)
            ready = batch.tasks
            if plan_scope is not None:
                from cod_doc.services import plan_service

                plan = plan_service.get_by_scope(session, plan_scope, project_id=project_id)
                if plan is None:
                    # Плана с таким scope в проекте нет — готовых задач в нём тоже.
                    return None
                ready = [t for t in ready if t.plan_id == plan.row_id]
            if not ready:
                return None
            ready_ids = [t.row_id for t in ready if t.row_id is not None]
            locked = set(
                session.execute(
                    _select(TaskModel.row_id).where(
                        TaskModel.row_id.in_(ready_ids),
                        TaskModel.checked_out_by.isnot(None),
                    )
                ).scalars()
            )
            ready = [t for t in ready if t.row_id not in locked]
            if not ready:
                return None
            return {
                **task_to_dict(ready[0], session=session),
                "skipped_foreign": batch.skipped_foreign,
            }

    @mcp.tool(name="task_list")
    def task_list(
        project: str,
        status: Annotated[TaskStatus | None, EMPTY_IS_NONE] = None,
        priority: Annotated[Priority | None, EMPTY_IS_NONE] = None,
        plan_scope: str | None = None,
        section_letter: str | None = None,
        module: str | None = None,
        type: Annotated[TaskType | None, EMPTY_IS_NONE] = None,
        completed_since: str | None = None,
        updated_since: str | None = None,
        has_commit: bool | None = None,
        limit: int = 50,
        offset: int = 0,
        include_body: bool = False,
    ) -> TaskListPayload:
        """List DB tasks for a project — paginated, with filters (RFC 27 F7).

        Parameters
        ----------
        status:          Any canonical TaskStatus or legacy alias. Canonical:
                         backlog | todo | in_progress | in_review | blocked |
                         done | cancelled. Legacy aliases: pending ≡ todo,
                         in-progress ≡ in_progress. Single source of truth:
                         cod_doc/services/task_status_machine.py +
                         skill `task-standard`.
        priority:        critical | high | medium | low
        plan_scope:      restrict to one plan by its scope; unknown scope → error
        section_letter:  section letter within the plan; requires plan_scope
                         (without it → error); unknown letter → error
        module:          product module key (story_section_list) — tasks of that
                         module's section in the `stream` plan; unknown key → error
        type:            feature | test | bug | refactor | migration | docs | chore
        completed_since: ISO-8601 date/datetime (UTC-normalized) — only tasks
                         with completed_at >= value; unparseable string → error
        updated_since:   ISO-8601 date/datetime — only tasks with
                         last_updated >= value
        has_commit:      True — only tasks with a non-empty completed_commit;
                         False — only without one; None — no filter
        limit:           max rows to return (default 50; cap large projects)
        offset:          rows to skip (for pagination)
        include_body:    if False (default), description/acceptance are omitted —
                         returns compact rows safe for context windows.

        Examples
        --------
        Tasks closed in the last 10 days with a commit sha:
        ``task_list(project, status='done', completed_since='2026-09-16', has_commit=True)``

        Open tasks of section C of plan X:
        ``task_list(project, plan_scope='X', section_letter='C', status='todo')``

        Returns
        -------
        {"items": [...], "total": <matching count>, "limit": ..., "offset": ...}
        Each item row carries ``plan_scope`` / ``section_letter`` resolved
        from plan / plan_section, and ``module_key`` (null outside `stream`).
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service

        sf, _ = session_factory(project)
        status_enum = TaskStatus(status) if status else None
        priority_enum = Priority(priority) if priority else None
        type_enum = TaskType(type) if type else None
        completed_dt = task_service.parse_since(completed_since) if completed_since else None
        updated_dt = task_service.parse_since(updated_since) if updated_since else None
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            total = task_service.count_for_project(
                session,
                project_id,
                status=status_enum,
                priority=priority_enum,
                plan_scope=plan_scope,
                section_letter=section_letter,
                module=module,
                type=type_enum,
                completed_since=completed_dt,
                updated_since=updated_dt,
                has_commit=has_commit,
            )
            tasks = task_service.list_for_project(
                session,
                project_id,
                status=status_enum,
                priority=priority_enum,
                plan_scope=plan_scope,
                section_letter=section_letter,
                module=module,
                type=type_enum,
                completed_since=completed_dt,
                updated_since=updated_dt,
                has_commit=has_commit,
                limit=limit,
                offset=offset,
            )
            items = []
            for t in tasks:
                row = task_to_dict(t, session=session)
                if not include_body:
                    row.pop("description", None)
                    row.pop("acceptance", None)
                items.append(row)

        return {"items": items, "total": total, "limit": limit, "offset": offset}

    @mcp.tool(name="task_stale")
    def task_stale(
        project: str,
        threshold_hours: float = 24.0,
    ) -> list[TaskPayload]:
        """List in-progress tasks idle longer than threshold_hours (default 24h).

        Surfaces stuck agents — tasks whose last revision was more than
        ``threshold_hours`` ago. Sorted oldest-first.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            tasks = task_service.list_stale_in_progress(
                session, project_id, threshold_hours=threshold_hours
            )
        return [task_to_dict(t) for t in tasks]

    @mcp.tool(name="task_log_progress")
    def task_log_progress(
        project: str,
        task_id: str,
        message: str,
        author: str = "mcp",
    ) -> TaskPayload:
        """Record a progress note on an in-progress task.

        Touches ``last_updated`` (so the task no longer looks stale) and
        writes a TASK revision with op=progress carrying the message.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import checkout_service, task_service
        from cod_doc.services.task_service import TaskNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                project_id = require_project_id(session, project)
                checkout_service.warn_if_no_checkout(
                    session, task_id, author, project_id=project_id
                )
                t = task_service.log_progress(
                    session,
                    project_id=project_id,
                    task_id=task_id,
                    message=message,
                    author=author,
                )
        except TaskNotFoundError:
            raise ValueError(f"Task '{task_id}' not found.") from None
        return task_to_dict(t)

    @mcp.tool(name="task_heartbeat_context")
    def task_heartbeat_context(
        project: str,
        task_id: str,
        since_revision_id: str | None = None,
    ) -> HeartbeatPayload:
        """Compact iteration-start snapshot for an agent (PCA-010, proposal 02).

        Replaces the ``get_master + task_get + read_context`` triple with one
        composed call: task summary, ancestry (project/plan/section/story),
        linked-docs summary (slugs/sha only, no full bodies), and a
        ``recent_changes`` list filtered by ``since_revision_id`` cursor.

        Payload stays well under 4 KB (title trimmed to 160 chars,
        blocked_by capped at 16 ids, recent_changes capped at 20 entries).
        Cold-start (no cursor) returns an empty ``recent_changes``.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import heartbeat_service
        from cod_doc.services.task_service import TaskNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                return heartbeat_service.heartbeat_context(
                    session,
                    project_id=require_project_id(session, project),
                    task_id=task_id,
                    since_revision_id=since_revision_id,
                )
        except TaskNotFoundError:
            raise ValueError(f"Task '{task_id}' not found.") from None

    @mcp.tool(name="task_summary")
    def task_summary(project: str) -> TaskSummary:
        """Aggregate task counts for a project — by status and priority.

        Cheap O(1) call (two GROUP BY queries) — safe for large projects
        where a full task.list would blow the context window.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            return task_service.summarize_for_project(session, project_id)

    @mcp.tool(name="task_get")
    def task_get(project: str, task_id: str) -> dict[str, object]:
        """Get a single DB task by its task_id (e.g. COD-011).

        On hit returns the task dict (``task_id`` field present).

        On miss (PCA-938) returns a structured hint payload — never bare ``null``
        — so agents can recover without reading docs::

            {
              "task_id": null,
              "found": false,
              "requested_task_id": "<what you passed>",
              "hint": "task_id 'X' not found in project 'Y'. Try task_list to "
                      "browse or task_find_duplicate to search by title.",
              "related_tools": ["task_list", "task_find_duplicate"]
            }

        Also accepts an 8-char YAML-hash ID (e.g. 'a27d4e9e') as a fallback —
        searches the project's tasks.yaml when not found in the DB.
        """
        import re

        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service
        from cod_doc.services.project_lookup import ProjectNotFoundError

        sf, entry = session_factory(project)
        with transactional(sf) as session:
            try:
                pid: ProjectId | None = require_project_id(session, project)
            except ProjectNotFoundError:
                # Проекта нет в БД — ниже остаётся YAML-фолбэк и miss-hint.
                pid = None
            t = None if pid is None else task_service.get(session, task_id, project_id=pid)
            if t is not None:
                out: dict[str, object] = dict(task_to_dict(t, session=session))
                if t.task_id != task_id:
                    # CLO-030: провизорный ID закреплён push'ем — нашли по алиасу.
                    out["renamed_from"] = task_id
                    out["renamed_to"] = t.task_id
                    out["note"] = f"{task_id} переименовано в {t.task_id}"
                return out

        # Fallback: search YAML tasks when task_id looks like an 8-char hex hash
        if re.match(r"^[0-9a-f]{8}$", task_id, re.IGNORECASE):
            from cod_doc.core.project import Project

            proj = Project(entry)
            for yaml_task in proj._load_tasks():
                if yaml_task.id == task_id:
                    return {**yaml_task.to_dict()}

        return {
            "task_id": None,
            "found": False,
            "requested_task_id": task_id,
            "hint": (
                f"task_id {task_id!r} not found in project {project!r}. "
                "Try task_list to browse pending tasks, or "
                "task_find_duplicate(title=...) to search by title."
            ),
            "related_tools": ["task_list", "task_find_duplicate"],
        }

    @mcp.tool(name="task_create")
    def task_create(
        project: str,
        title: str,
        type: TaskType,
        priority: Priority,
        plan_scope: str | None = None,
        section_letter: str | None = None,
        module: str | None = None,
        task_id: str | None = None,
        id_prefix: str | None = None,
        description: str | None = None,
        acceptance: str | None = None,
        blocked_by: list[str] | None = None,
        affects_files: list[str] | None = None,
        story_id: str | None = None,
        addresses: list[str] | None = None,
        author: str = "mcp",
        reason: str | None = None,
        allow_duplicate: bool = False,
        dry_run: bool = False,
        idempotency_key: str | None = None,
    ) -> dict[str, object]:
        """Create a new DB task under one of three roots.

        Root: a plan section (``plan_scope`` + ``section_letter``; ``story_id``
        optional), a story (``story_id`` alone — its module is used), or a product
        module (``module``, support work without a story). Without a plan the task
        lands in the project's `stream` plan, in the section of that module.

        task_id (explicit, e.g. 'COD-042') and id_prefix (e.g. 'COD', for
        auto-numbering) are both optional. Without them the prefix is derived
        from the plan: the most frequent prefix among the plan's existing tasks,
        else from the plan scope ('adoption-2026-08' → 'ADO'). An explicit
        task_id already taken in the project raises an error naming
        ``next_free_id`` (the next free number with the same prefix); no SQL
        text reaches the caller. type: feature|test|bug|refactor|migration|docs|chore.
        priority: critical|high|medium|low.

        To discover valid ``section_letter`` values for a plan, call
        ``plan_sections_list(project, plan_scope)`` (PCA-941).

        Structured fields (C1):
        - blocked_by: list of blocking task IDs (e.g. ['COD-034'])
        - affects_files: list of paths this task touches
        - acceptance: acceptance criterion (free-text)
        - story_id: related user story ID (e.g. 'US-004'); without a plan it
          is the root and the story must belong to a module (story_set_section)
        - addresses: open questions this task works on (e.g. ['Q-021']);
          each gets an ``addressed_by`` link to the new task, in the same
          transaction. The response echoes them as ``addresses``.

        Duplicate guard: by default (allow_duplicate=False) the service
        rejects a new task whose normalized title matches an existing task
        in the same project; the response carries `duplicate_of`. Pass
        `allow_duplicate=True` to bypass.

        AFT-012 (RFC 27 F13): when ``affects_files`` contains absolute paths
        outside the project's ``root_path``, the response carries a
        ``warnings`` list naming those paths (creation is NOT rejected).
        """
        from pathlib import PurePath

        from sqlalchemy.exc import IntegrityError

        from cod_doc.infra.db import transactional
        from cod_doc.infra.models import ProjectModel
        from cod_doc.infra.repositories import PlanRepository, PlanSectionRepository
        from cod_doc.mcp.tools import _idempotency
        from cod_doc.services import task_service
        from cod_doc.services.task_locality import foreign_paths_warning
        from cod_doc.services.task_service import DuplicateTaskError
        from cod_doc.services.validation import ValidationError

        # Idempotency short-circuit: if we've already seen this key for
        # task_create in this process, return the cached result.
        cached = _idempotency.check("task_create", idempotency_key)
        if cached is not None:
            return dict(cached, idempotent_replay=True)

        task_service.check_root(
            plan=plan_scope, section=section_letter, story_id=story_id, module=module
        )
        sf, _ = session_factory(project)
        plan_id: int | None = None
        section_id: int | None = None

        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            if plan_scope is not None and section_letter is not None:
                plan = PlanRepository(session).get_by_scope(plan_scope, project_id=project_id)
                if plan is None or plan.row_id is None:
                    raise ValueError(f"Plan '{plan_scope}' not found.")
                sections = PlanSectionRepository(session).list_for_plan(plan.row_id)
                section = next(
                    (s for s in sections if s.letter.upper() == section_letter.upper()), None
                )
                if section is None or section.row_id is None:
                    letters = ", ".join(s.letter for s in sections)
                    raise ValueError(f"Section '{section_letter}' not found. Available: {letters}")
                plan_id, section_id = plan.row_id, section.row_id

        try:
            with transactional(sf, commit=not dry_run) as session:
                t = task_service.create(
                    session,
                    project_id=project_id,
                    plan_id=plan_id,
                    section_id=section_id,
                    title=title,
                    type=TaskType(type),
                    priority=Priority(priority),
                    author=author,
                    task_id=task_id,
                    id_prefix=id_prefix,
                    description=description,
                    acceptance=acceptance,
                    affected_files=affects_files,
                    blocked_by=blocked_by,
                    story_id=story_id,
                    module=module,
                    reason=reason,
                    allow_duplicate=allow_duplicate,
                )
                result: dict[str, object] = dict(task_to_dict(t, session=session))
                if addresses:
                    result["addresses"] = _link_addressed_questions(
                        session, project_id, t.task_id, addresses, author
                    )
                # Чужим может быть только абсолютный путь — без них lookup
                # root_path не нужен (и не трогаем лишний раз БД).
                if affects_files and any(PurePath(p).is_absolute() for p in affects_files):
                    project_row = session.get(ProjectModel, project_id)
                    root_path = project_row.root_path if project_row is not None else ""
                    warning = foreign_paths_warning(affects_files, root_path)
                    if warning is not None:
                        result["warnings"] = [warning]
        except DuplicateTaskError as exc:
            raise ValueError(
                f"duplicate_of={exc.existing_task_id} "
                f"normalized={exc.normalized_title!r} — pass allow_duplicate=True to override"
            ) from exc
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc
        except IntegrityError:
            # Текст драйвера несёт SQL и параметры — агенту он не уходит.
            raise ValueError(
                "conflict: task violates a unique constraint; retry with another task_id"
            ) from None

        if dry_run:
            result["dry_run"] = True
        else:
            _idempotency.store("task_create", idempotency_key, result)
        # PCA-949: recommended skills based on tool-name triggers.
        # Admin-only for agent flow (AGT-010): agents using --profile agent
        # see skill bodies inlined in agent_pick().navigation.applicable_skills
        # — they don't need separate recommended_skills hints.
        from cod_doc.services.skill_service import recommend_for_tool

        recs = recommend_for_tool("task_create")
        if recs:
            result["recommended_skills"] = recs[:3]
        return result

    @mcp.tool(name="task_create_many")
    def task_create_many(
        project: str,
        plan_scope: str,
        section_letter: str,
        items: list[dict[str, object]],
        author: str = "mcp",
        continue_on_error: bool = False,
    ) -> TaskBatchPayload:
        """Create many tasks in a single transaction (PCA-946).

        Each ``items`` element accepts the same keys as ``task_create`` except
        ``project / plan_scope / section_letter / author`` (taken from outer
        args). The plan section is the root of every item, so ``module`` in an
        item is an error: create such tasks with ``task_create``. Common shape::

            {"title": "...", "type": "feature", "priority": "medium",
             "id_prefix": "FOO", "description": "...",
             "blocked_by": [...], "story_id": "US-1"}

        Default behaviour: one transaction — the first item error rolls back
        the whole batch (``committed=False``, ``created=[]``). With
        ``continue_on_error=True`` each item runs in its own savepoint: a
        failed item rolls back only itself, successful items commit.

        Returns ``{"created": [task_dict, ...], "errors": [...], "committed":
        bool}``. Guarantee: ``created`` lists only tasks that are in the DB.
        Each ``errors`` element is ``{"index", "title", "message", "code"}``;
        ``code`` is ``conflict`` (task_id taken or unique constraint),
        ``duplicate`` (same normalized title), ``validation`` (bad input) or
        ``internal`` (batch-level failure, ``index``/``title`` are None).
        A ``conflict`` for a taken task_id also carries ``next_free_id``.
        ``message`` never contains SQL text.
        """
        from sqlalchemy.exc import IntegrityError

        from cod_doc.infra.db import transactional
        from cod_doc.infra.repositories import PlanRepository, PlanSectionRepository
        from cod_doc.infra.sql_helpers import ensure_outer_transaction
        from cod_doc.services import task_service
        from cod_doc.services.task_service import DuplicateTaskError, DuplicateTaskIdError
        from cod_doc.services.validation import ValidationError

        sf, _ = session_factory(project)

        # Resolve plan + section once.
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            plan = PlanRepository(session).get_by_scope(plan_scope, project_id=project_id)
            if plan is None or plan.row_id is None:
                raise ValueError(f"Plan '{plan_scope}' not found.")
            sections = PlanSectionRepository(session).list_for_plan(plan.row_id)
            section = next(
                (s for s in sections if s.letter.upper() == section_letter.upper()),
                None,
            )
            if section is None or section.row_id is None:
                raise ValueError(f"Section '{section_letter}' not found in plan {plan_scope!r}")
            plan_id, section_id = plan.row_id, section.row_id

        created: list[TaskPayload] = []
        errors: list[TaskBatchError] = []
        committed = False

        def _item_error(i: int, title: object, exc: Exception) -> TaskBatchError:
            if isinstance(exc, DuplicateTaskIdError):
                return {
                    "index": i,
                    "title": title,
                    "message": str(exc),
                    "code": "conflict",
                    "next_free_id": exc.next_free_id,
                }
            if isinstance(exc, IntegrityError):
                # Ни str(exc) (SQL и параметры), ни str(exc.orig): у psycopg
                # там DETAIL «Key (col)=(value) already exists» — значения
                # полей. Наружу только фиксированный текст.
                return {
                    "index": i,
                    "title": title,
                    "message": "unique constraint conflict",
                    "code": "conflict",
                }
            code: Literal["duplicate", "validation"] = (
                "duplicate" if isinstance(exc, DuplicateTaskError) else "validation"
            )
            return {"index": i, "title": title, "message": str(exc), "code": code}

        def _run_in_session(session: Session) -> None:
            nonlocal created, errors
            # STO-022: без внешней транзакции RELEASE savepoint'а на SQLite
            # коммитит элемент, и откат батча его уже не отменит.
            ensure_outer_transaction(session)
            for i, spec in enumerate(items):
                title = spec.get("title")
                if not title:
                    errors.append(
                        {
                            "index": i,
                            "title": None,
                            "message": "missing 'title'",
                            "code": "validation",
                        }
                    )
                    if not continue_on_error:
                        raise ValueError(f"items[{i}]: missing 'title'")
                    continue
                try:
                    with session.begin_nested():
                        item = _TaskSpec.model_validate(spec)
                        t = task_service.create(
                            session,
                            project_id=project_id,
                            plan_id=plan_id,
                            section_id=section_id,
                            title=item.title,
                            type=TaskType(item.type),
                            priority=Priority(item.priority),
                            author=author,
                            task_id=item.task_id,
                            id_prefix=item.id_prefix,
                            description=item.description,
                            acceptance=item.acceptance,
                            affected_files=item.affects_files,
                            blocked_by=item.blocked_by,
                            story_id=item.story_id,
                            module=item.module,
                            reason=item.reason,
                            allow_duplicate=bool(item.allow_duplicate),
                        )
                        task_dict = task_to_dict(t, session=session)
                    created.append(task_dict)
                except (
                    DuplicateTaskIdError,
                    DuplicateTaskError,
                    ValidationError,
                    ValueError,
                    IntegrityError,
                ) as exc:
                    errors.append(_item_error(i, title, exc))
                    if not continue_on_error:
                        raise
            # Номер, свободный в момент конфликта, мог занять следующий
            # элемент батча — next_free_id пересчитывается по итогу батча.
            for err in errors:
                if "next_free_id" in err:
                    prefix = err["next_free_id"].split("-", 1)[0]
                    err["next_free_id"] = task_service._next_task_id(session, project_id, prefix)

        try:
            with transactional(sf) as session:
                _run_in_session(session)
            committed = True
        except Exception as exc:
            committed = False
            # Батч откатан целиком: в created не должно остаться задач,
            # которых нет в БД.
            created = []
            if not errors:
                # Сюда доходят только не-доменные сбои (доменные уже записаны
                # в errors по элементу): str() от OperationalError или
                # IntegrityError на коммите несёт SQL и параметры. Клиенту —
                # тип, traceback — в DEBUG-лог сервера.
                logger.warning("task_create_many batch failed: %s", type(exc).__name__)
                logger.debug("task_create_many batch failed", exc_info=exc)
                errors.append(
                    {
                        "index": None,
                        "title": None,
                        "message": f"{type(exc).__name__}: batch rolled back",
                        "code": "internal",
                    }
                )

        return {"created": created, "errors": errors, "committed": committed}

    @mcp.tool(name="task_set_blocker")
    def task_set_blocker(
        project: str,
        task_id: str,
        reason: str,
        author: str = "mcp",
    ) -> TaskPayload:
        """Mark a task as externally blocked (free-text reason).

        Distinct from task→task ``dependency`` edges; ``reason`` records
        external blockers like "waiting on stakeholder X" or "spec missing".
        Use task.clear_blocker to lift it.
        Ответ имеет форму task_get (plan_scope, section_letter, blocked_by,
        affects_files, story_id заполнены).
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service
        from cod_doc.services.task_service import TaskNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                project_id = require_project_id(session, project)
                from cod_doc.services import checkout_service as _co

                _co.warn_if_no_checkout(session, task_id, author, project_id=project_id)
                t = task_service.set_blocker(
                    session,
                    project_id=project_id,
                    task_id=task_id,
                    reason=reason,
                    author=author,
                )
                from cod_doc.services import activity_service

                activity_service.emit(
                    session,
                    project_id,
                    "task.blocked",
                    actor_kind=actor_kind_for_author(author),
                    actor_id=author,
                    scope_kind="task",
                    scope_id=task_id,
                    payload={"reason": reason},
                    summary=f"Task {task_id} blocked: {reason[:120]}",
                )
                out = task_to_dict(t, session=session)
        except TaskNotFoundError:
            raise ValueError(f"Task '{task_id}' not found.") from None
        return out

    @mcp.tool(name="task_clear_blocker")
    def task_clear_blocker(
        project: str,
        task_id: str,
        author: str = "mcp",
    ) -> TaskPayload:
        """Clear the external blocker on a task (no-op if already clear).

        Ответ имеет форму task_get (plan_scope, section_letter, blocked_by,
        affects_files, story_id заполнены).
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import activity_service, task_service
        from cod_doc.services.task_service import TaskNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                project_id = require_project_id(session, project)
                t = task_service.clear_blocker(
                    session, project_id=project_id, task_id=task_id, author=author
                )
                activity_service.emit(
                    session,
                    project_id,
                    "task.unblocked",
                    actor_kind=actor_kind_for_author(author),
                    actor_id=author,
                    scope_kind="task",
                    scope_id=task_id,
                    summary=f"Task {task_id} unblocked by {author}",
                )
                out = task_to_dict(t, session=session)
        except TaskNotFoundError:
            raise ValueError(f"Task '{task_id}' not found.") from None
        return out

    @mcp.tool(name="task_remove_dependency")
    def task_remove_dependency(
        project: str,
        task_id: str,
        blocker_id: str,
        author: str = "mcp",
        reason: str | None = None,
    ) -> TaskPayload:
        """Remove a task→task ``dependency`` edge (task ← blocked by ← blocker).

        Inverse of the ``blocked_by`` list accepted by ``task_create``:
        deletes the ``dependency`` row (kind='blocks', from=task_id →
        to=blocker_id). Raises if either task is unknown or no such edge
        exists (not idempotent). Writes a TASK revision
        (op=remove_dependency) and emits ``task.dependency_removed``.
        Inverse operation — ``task_add_dependency``.
        Ответ имеет форму task_get (plan_scope, section_letter, blocked_by,
        affects_files, story_id заполнены).
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service
        from cod_doc.services.task_service import DependencyNotFoundError, TaskNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                project_id = require_project_id(session, project)
                t = task_service.remove_dependency(
                    session,
                    project_id=project_id,
                    task_id=task_id,
                    blocker_task_id=blocker_id,
                    author=author,
                    reason=reason,
                )
                out = task_to_dict(t, session=session)
        except TaskNotFoundError as exc:
            raise ValueError(f"Task '{exc}' not found.") from None
        except DependencyNotFoundError as exc:
            raise ValueError(str(exc)) from None
        return out

    @mcp.tool(name="task_add_dependency")
    def task_add_dependency(
        project: str,
        task_id: str,
        blocker_id: str,
        note: str,
        author: str = "mcp",
        reason: str | None = None,
        adopt: bool = False,
    ) -> TaskDependencyPayload:
        """Add a task→task ``dependency`` edge (task ← blocked by ← blocker) with a note.

        Upsert (RFC 26 §3.2, ADO-202): no edge — create it (op=add_dependency);
        edge exists with a different ``note`` — update it
        (op=update_dependency_note); edge exists with the same note — no-op
        (op=None, no revision, no event); ``adopt=True`` on a match writes a
        revision without changing data (op=adopt_dependency) — legalises an
        edge written outside the app.

        ``note`` is required, also with ``adopt``: the motivation of the edge.
        Refuses an edge that would close a cycle (the error names the path)
        and a self-loop; both tasks must belong to ``project``.

        The edge instantly removes the task from ``plan_ready``,
        ``task_next_ready`` and ``agent_pick`` (``ready_tasks`` is an SQL view).
        Response — the task plus ``op`` and ``warnings`` (list of
        ``{code, message}``: blocker_closed, task_in_progress, cross_plan,
        transitive; may be empty). Inverse operation — ``task_remove_dependency``.
        Ответ имеет форму task_get (plan_scope, section_letter, blocked_by,
        affects_files, story_id заполнены) плюс ``op`` и ``warnings``.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service
        from cod_doc.services.task_service import TaskNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                project_id = require_project_id(session, project)
                change = task_service.add_dependency(
                    session,
                    project_id=project_id,
                    task_id=task_id,
                    blocker_task_id=blocker_id,
                    note=note,
                    author=author,
                    reason=reason,
                    adopt=adopt,
                )
                warnings = task_service.dependency_warnings(
                    session,
                    project_id=project_id,
                    task_id=task_id,
                    blocker_task_id=blocker_id,
                )
                out: TaskDependencyPayload = {
                    **task_to_dict(change.task, session=session),
                    "op": change.op,
                    "warnings": warnings,
                }
        except TaskNotFoundError as exc:
            raise ValueError(f"Task '{exc}' not found.") from None
        return out

    @mcp.tool(name="task_list_blocked")
    def task_list_blocked(
        project: str,
    ) -> list[TaskPayload]:
        """List tasks with an external blocker set (excluding DONE tasks)."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            tasks = task_service.list_blocked(session, project_id)
        return [task_to_dict(t) for t in tasks]

    @mcp.tool(name="task_find_duplicate")
    def task_find_duplicate(
        project: str,
        title: str,
    ) -> TaskPayload | None:
        """Probe for a same-title task in the project (read-only, no insert).

        Returns the existing task dict if found, else None. Comparison is
        case/punctuation/whitespace-insensitive on the normalized title.
        Useful for UI previews ("did you mean COD-042?") before submitting.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            existing = task_service.find_duplicate_by_title(session, project_id, title)
        return task_to_dict(existing) if existing else None

    @mcp.tool(name="task_update_status")
    def task_update_status(
        project: str,
        task_id: str,
        new_status: TaskStatus,
        author: str = "mcp",
        reason: str | None = None,
        dry_run: bool = False,
        blocked_by: list[str] | None = None,
        waiting_for: str | None = None,
    ) -> dict[str, object]:
        """Update a task's status directly.

        new_status accepts the full 7-state TaskStatus taxonomy (proposal 08):

            backlog       — parked, not on the active heartbeat
            todo          — ready to work, not picked up (≡ legacy ``pending``)
            in_progress   — owned by a worker via task_checkout
                            (≡ legacy ``in-progress``; transition todo → in_progress
                             MUST go through task_checkout, not this tool)
            in_review     — explicit waiting posture (approval / review)
            blocked       — waiting on another task / external state
            done          — closed (use task.complete for guarded transition)
            cancelled     — intentionally abandoned

        Legal transitions and aliases are the single source of truth in
        cod_doc/services/task_status_machine.py (ALLOWED_TRANSITIONS).
        Raises ValueError("Invalid status transition: …") on illegal edges.

        ``blocked`` needs a cause (WRK-004): ``blocked_by`` (task IDs, stored as
        dependency edges) or ``waiting_for`` (the person or event expected,
        stored in ``blocked_reason``), each with ``reason`` saying what must
        happen. A cause recorded earlier (task_set_blocker, an open blocker) is
        enough. Moving back to todo / in_progress clears ``blocked_reason``.

        ``in_review`` waits for a human: put the awaited decision in ``reason``
        (approval_request moves linked tasks there itself).

        Does not validate blocking dependencies — use task.complete for the
        guarded done transition.

        See also: skill ``task-standard`` (status semantics + when to dispatch
        a task into each bucket).
        Ответ имеет форму task_get (plan_scope, section_letter, blocked_by,
        affects_files, story_id заполнены).
        """
        from cod_doc.domain.entities import TaskStatus
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service
        from cod_doc.services.task_service import TaskNotFoundError
        from cod_doc.services.task_status_machine import StatusTransitionError

        sf, _ = session_factory(project)
        try:
            with transactional(sf, commit=not dry_run) as session:
                project_id = require_project_id(session, project)
                t = task_service.update_status(
                    session,
                    project_id=project_id,
                    task_id=task_id,
                    new_status=TaskStatus(new_status),
                    author=author,
                    reason=reason,
                    blocked_by=blocked_by or (),
                    waiting_for=waiting_for,
                )
                # FLW-001: событие task.status_changed (с old_status) пишет сам
                # сервис; второе отсюда дублировало переход в ленте и метриках.
                out: dict[str, object] = dict(task_to_dict(t, session=session))
        except TaskNotFoundError:
            raise ValueError(f"Task '{task_id}' not found.") from None
        except StatusTransitionError as exc:
            raise ValueError(f"Invalid status transition: {exc}") from exc
        if dry_run:
            out["dry_run"] = True
        return out

    @mcp.tool(name="task_update")
    def task_update(
        project: str,
        task_id: str,
        description: str | None = None,
        acceptance: str | None = None,
        priority: Annotated[str, one_of(Priority)] | None = None,
        affects_files: list[str] | None = None,
        affects_files_mode: Annotated[str, one_of(AFFECTS_FILES_MODES)] = "replace",
        author: str = "mcp",
        reason: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, object]:
        """Groom an existing task: description / acceptance / priority / affects_files.

        ADO-067: до этого тула правка этих полей была доступна только из web —
        агент не мог переформулировать скоуп собственной задачи или
        переоценить приоритет штатным путём. AFT-021 добавил ``affects_files``:
        до него набор задавался только в ``task_create``.

        Передавай только те поля, которые меняешь; ``None`` = «не трогать».
        Пустая строка — легальное значение (очистить поле). Хотя бы одно поле
        обязательно, иначе ValueError.

        priority: critical | high | medium | low.

        affects_files + affects_files_mode (replace | add | remove, default
        replace): ``replace`` — набор становится ровно этим списком (``[]``
        очищает), ``add`` / ``remove`` — добавить / убрать перечисленные пути.
        Дубли схлопываются, обрамляющие пробелы срезаются. ValueError — пустой
        путь и невидимые символы: управляющие, bidi, U+200B, BOM, разделители
        строк, суррогаты, филлеры. Исключение — ZWJ/ZWNJ (U+200D/U+200C): они
        входят в эмодзи-последовательности и письменности и допустимы.
        ``../``, обратные слэши и абсолютные пути пишутся как есть:
        путь — метка локальности, файловых операций по нему нет. Пути вне
        ``root_path`` проекта не отклоняются — ответ несёт ``warnings``
        (AFT-012). Набор влияет на локальность задачи в ``task_next_ready`` /
        ``plan_ready`` (RFC 27 F13). CLI-эквивалент очистки
        (``affects_files=[]``) — ``cod-doc task update --clear-affects-files``:
        повторяемая опция не умеет передать пустой список.

        ``task_id`` ищется только в ``project``: задача другого проекта общей
        БД — «not found».

        Не меняет ``title`` (идентичность задачи), ``status`` (см.
        ``task_update_status`` / ``task_checkout``) и принадлежность плану.

        Каждое изменённое поле оставляет отдельную TASK-ревизию и activity
        event; неизменившееся значение — no-op без ревизии. Ревизию
        ``affects_files`` откатывает ``revision_revert``. ``updated_fields``
        перечисляет переданные поля; ``affects_files`` попадает туда, только
        если набор действительно изменился.

        ``dry_run=True`` валидирует и возвращает результат, откатывая транзакцию.
        """
        from cod_doc.domain.entities import Priority
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service
        from cod_doc.services.task_service import TaskNotFoundError

        if (
            description is None
            and acceptance is None
            and priority is None
            and affects_files is None
        ):
            raise ValueError(
                "task_update: pass at least one of "
                "description / acceptance / priority / affects_files."
            )
        if affects_files_mode not in AFFECTS_FILES_MODES:
            raise ValueError(
                f"Unknown affects_files_mode: {affects_files_mode!r}; "
                f"expected one of {list(AFFECTS_FILES_MODES)}"
            )
        priority_enum: Priority | None = None
        if priority is not None:
            try:
                priority_enum = Priority(priority)
            except ValueError:
                raise ValueError(
                    f"Unknown priority: {priority!r}; expected one of {[p.value for p in Priority]}"
                ) from None

        sf, _ = session_factory(project)
        changed: list[str] = []
        warnings: list[str] = []
        try:
            with transactional(sf, commit=not dry_run) as session:
                pid = require_project_id(session, project)
                # Один поиск в скоупе проекта до правок: задача чужого проекта —
                # «not found» сразу, и ``t`` дальше всегда задача.
                t = task_service.get(session, task_id, project_id=pid)
                if t is None:
                    raise TaskNotFoundError(task_id)
                if description is not None:
                    t = task_service.update_description(
                        session,
                        project_id=pid,
                        task_id=task_id,
                        new_description=description,
                        author=author,
                        reason=reason,
                    )
                    changed.append("description")
                if acceptance is not None:
                    t = task_service.update_acceptance(
                        session,
                        project_id=pid,
                        task_id=task_id,
                        new_acceptance=acceptance,
                        author=author,
                        reason=reason,
                    )
                    changed.append("acceptance")
                if priority_enum is not None:
                    t = task_service.update_priority(
                        session,
                        project_id=pid,
                        task_id=task_id,
                        new_priority=priority_enum,
                        author=author,
                        reason=reason,
                    )
                    changed.append("priority")
                if affects_files is not None:
                    change = task_service.update_affects_files(
                        session,
                        project_id=pid,
                        task_id=task_id,
                        paths=affects_files,
                        mode=affects_files_mode,
                        author=author,
                        reason=reason,
                    )
                    t = change.task
                    warnings.extend(change.warnings)
                    if change.changed:
                        changed.append("affects_files")
                out: dict[str, object] = dict(task_to_dict(t, session=session))
        except TaskNotFoundError:
            raise ValueError(f"Task '{task_id}' not found.") from None
        out["updated_fields"] = changed
        if warnings:
            out["warnings"] = warnings
        if dry_run:
            out["dry_run"] = True
        return out

    @mcp.tool(name="task_set_estimate")
    def task_set_estimate(
        project: str,
        task_id: str,
        person_hours: float | None,
        author: str = "mcp",
        reason: str | None = None,
    ) -> TaskPayload:
        """Set or clear a task's estimate in person-hours (RFC 36 §3.2.3, ROAD-009).

        Effort of one executor (human or agent), not a duration and not a
        deadline: the roadmap uses it as the task's weight in the queue and
        never writes a date from it. ``person_hours=null`` clears the estimate;
        ``<= 0`` raises ``ValueError`` and writes nothing. Writes a revision
        (``op=estimate``) and a ``task.estimate_changed`` event; an unchanged
        value is a no-op.

        Ответ имеет форму task_get плюс ``estimate_person_hours``.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service
        from cod_doc.services.task_service import TaskNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                t = task_service.set_estimate(
                    session,
                    project_id=require_project_id(session, project),
                    task_id=task_id,
                    person_hours=person_hours,
                    author=author,
                    reason=reason,
                )
                return task_to_dict(t, session=session)
        except TaskNotFoundError:
            raise ValueError(f"Task '{task_id}' not found.") from None

    @mcp.tool(name="task_move_to_section")
    def task_move_to_section(
        project: str,
        task_ids: list[str],
        plan_scope: str,
        section_letter: str,
        author: str = "mcp",
        reason: str | None = None,
        continue_on_error: bool = False,
        dry_run: bool = False,
    ) -> dict[str, object]:
        """Move tasks into another section of the SAME plan — backlog grooming.

        Секции плана — единственная группировка бэклога, но перекладывать
        между ними было нечем ни из MCP, ни из CLI: единственным путём
        оставался прямой SQL, который не пишет ни ревизии, ни события.

        Целевая секция задаётся буквой (`section_letter`) в плане
        `plan_scope` — как в ``task_create`` / ``task_create_many``.
        Смена плана не поддерживается: задача и секция обязаны принадлежать
        одному плану.

        Батч идёт одной транзакцией: по умолчанию любая ошибка откатывает
        весь перенос. С ``continue_on_error=True`` ошибки собираются
        по-задачно, успешные переносы коммитятся. Каждая задача получает
        свою ревизию и своё событие ``task.section_changed`` — одно событие
        на весь батч уничтожило бы по-задачную историю.

        Задача, уже лежащая в целевой секции, попадает в ``skipped``, а не в
        ``errors``, и ревизии не пишет.

        ``dry_run=True`` проверяет и возвращает результат, откатывая транзакцию.

        Returns ``{"moved": [...], "skipped": [...], "errors": [{"task_id",
        "message"}, ...], "section": {...}, "committed": bool}``.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.infra.repositories import PlanRepository, PlanSectionRepository
        from cod_doc.services import task_service
        from cod_doc.services.task_service import (
            CrossPlanMoveError,
            SectionNotFoundError,
            TaskMoveErrorPayload,
            TaskNotFoundError,
        )

        if not task_ids:
            raise ValueError("task_move_to_section: task_ids is empty.")

        sf, _ = session_factory(project)

        moved: list[TaskPayload] = []
        skipped: list[str] = []
        errors: list[TaskMoveErrorPayload] = []
        committed = False

        with transactional(sf, commit=not dry_run) as session:
            project_id = require_project_id(session, project)
            plan = PlanRepository(session).get_by_scope(plan_scope, project_id=project_id)
            if plan is None or plan.row_id is None:
                raise ValueError(f"Plan '{plan_scope}' not found.")
            sections = PlanSectionRepository(session).list_for_plan(plan.row_id)
            section = next(
                (s for s in sections if s.letter.upper() == section_letter.upper()),
                None,
            )
            if section is None or section.row_id is None:
                raise ValueError(f"Section '{section_letter}' not found in plan {plan_scope!r}")
            section_id = section.row_id

            for task_id in task_ids:
                try:
                    current = task_service.get(session, task_id, project_id=project_id)
                    if current is None:
                        raise TaskNotFoundError(task_id)
                    if current.section_id == section_id:
                        skipped.append(task_id)
                        continue
                    t = task_service.move_to_section(
                        session,
                        project_id=project_id,
                        task_id=task_id,
                        new_section_id=section_id,
                        author=author,
                        reason=reason,
                    )
                    moved.append(task_to_dict(t))
                except (TaskNotFoundError, SectionNotFoundError, CrossPlanMoveError) as exc:
                    # TaskNotFoundError несёт только task_id — без пояснения
                    # сообщение выходило «MV-001: MV-001».
                    message = (
                        f"task not found in project {project!r}"
                        if isinstance(exc, TaskNotFoundError)
                        else str(exc)
                    )
                    errors.append({"task_id": task_id, "message": message})
                    if not continue_on_error:
                        raise ValueError(f"{task_id}: {message}") from None
            committed = not dry_run

        result: dict[str, object] = {
            "moved": moved,
            "skipped": skipped,
            "errors": errors,
            "section": {
                "letter": section_letter.upper(),
                "title": section.title,
                "plan_scope": plan_scope,
            },
            "committed": committed,
        }
        if dry_run:
            result["dry_run"] = True
        return result

    @mcp.tool(name="task_move_to_plan")
    def task_move_to_plan(
        project: str,
        plan_scope: str,
        section_letter: str,
        task_ids: list[str] | None = None,
        from_section: str | None = None,
        author: str = "mcp",
        reason: str | None = None,
        continue_on_error: bool = False,
        dry_run: bool = False,
    ) -> dict[str, object]:
        """Move tasks into a section of ANOTHER plan of the same project (ADO-243).

        Разбор бэклога на тематические планы: внутри одного плана —
        ``task_move_to_section``, между планами — этот тул. Сохраняются
        ``task_id``, статус, замок, ревизии, документы задачи, связи с
        историями и рёбра зависимостей; меняются только план и секция.

        Задачи — либо ``task_ids``, либо ``from_section`` вида
        ``"<scope>:<letter>"`` (вся исходная секция); ровно одно из двух.
        Задача на замке чужого агента не переносится — сначала
        ``task_release``. Префикс новых задач целевого плана задаёт
        ``plan_create(id_prefix=...)``.

        Батч — одна транзакция: по умолчанию любая ошибка откатывает весь
        перенос; с ``continue_on_error=True`` ошибки копятся по-задачно.
        Каждая задача получает ревизию ``op=plan`` и событие
        ``task.plan_changed``. ``warnings`` перечисляет рёбра зависимостей,
        оказавшиеся между планами: ``plan_critical_path`` /
        ``plan_forward_chain`` / ``plan_reverse_chain`` их не видят.

        ``dry_run=True`` проверяет и возвращает результат, откатывая транзакцию.

        Returns ``{"moved": [...], "skipped": [...], "errors": [{"task_id",
        "message"}], "warnings": [...], "section": {...}, "committed": bool}``.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import task_service
        from cod_doc.services.checkout_service import CheckoutConflictError
        from cod_doc.services.task_service import (
            CrossPlanMoveError,
            SectionNotFoundError,
            TaskNotFoundError,
        )

        sf, _ = session_factory(project)
        try:
            with transactional(sf, commit=not dry_run) as session:
                project_id = require_project_id(session, project)
                res = task_service.move_tasks_to_plan(
                    session,
                    project_id=project_id,
                    plan_scope=plan_scope,
                    section_letter=section_letter,
                    author=author,
                    task_ids=task_ids,
                    from_section=from_section,
                    reason=reason,
                    continue_on_error=continue_on_error,
                )
                moved = [task_to_dict(t, session) for t in res.moved]
        except (
            TaskNotFoundError,
            SectionNotFoundError,
            CrossPlanMoveError,
            CheckoutConflictError,
        ) as exc:
            raise ValueError(str(exc)) from None

        result: dict[str, object] = {
            "moved": moved,
            "skipped": res.skipped,
            "errors": res.errors,
            "warnings": res.warnings,
            "section": {
                "letter": res.section_letter,
                "title": res.section_title,
                "plan_scope": res.plan_scope,
            },
            "committed": not dry_run,
        }
        if dry_run:
            result["dry_run"] = True
        return result

    @mcp.tool(name="task_complete")
    def task_complete(
        project: str,
        task_id: str,
        commit_sha: str | None = None,
        author: str = "mcp",
        reason: str | None = None,
        dry_run: bool = False,
        pr: int | None = None,
    ) -> dict[str, object]:
        """Mark a task done. Validates all blocking dependencies are done first.
        Raises if the task is already done or any blocker is not yet complete.

        ``reason`` is the closing summary shown on the task card; ``pr`` is the
        PR/MR number that closed the task (ADO-148).

        ``dry_run=True`` (PCA-944) validates the transition (blockers etc.)
        and returns the would-be result but rolls back the transaction.
        Ответ имеет форму task_get (plan_scope, section_letter, blocked_by,
        affects_files, story_id заполнены).
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import checkout_service
        from cod_doc.services.task_service import (
            TaskAlreadyDoneError,
            TaskBlockedError,
            TaskNotFoundError,
            complete,
        )

        sf, _ = session_factory(project)
        try:
            with transactional(sf, commit=not dry_run) as session:
                project_id = require_project_id(session, project)
                checkout_service.warn_if_no_checkout(
                    session, task_id, author, project_id=project_id
                )
                t = complete(
                    session,
                    project_id=project_id,
                    task_id=task_id,
                    author=author,
                    commit_sha=commit_sha,
                    reason=reason,
                    pr=pr,
                )
                # FLW-001: task.completed пишет сам task_service.complete — второе
                # событие отсюда было дублем того же вида.
                out: dict[str, object] = dict(task_to_dict(t, session=session))
        except TaskNotFoundError:
            raise ValueError(f"Task '{task_id}' not found.") from None
        except TaskAlreadyDoneError:
            raise ValueError(f"Task '{task_id}' is already done.") from None
        except TaskBlockedError as exc:
            raise ValueError(str(exc)) from exc
        if dry_run:
            out["dry_run"] = True
        return out
