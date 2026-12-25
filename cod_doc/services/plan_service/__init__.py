"""PlanService — read-paths over plans + projection export + graph queries.

COD-012/COD-021. The package holds the read paths and, in ``sections.py``,
the single write path for plans and plan sections: every mutation there
writes a revision and an activity event in the caller's transaction
(ADO-040, RFC 26 §3.1).

Public API (COD-012):
- `recalc` — derived status for the plan and each of its sections.
- `ready` — `ready_tasks` view filtered by plan, priority-ordered; project-wide
  work in queue order is `ready_service` (COR-043).
- `audit` — integrity checks: cycle detection + done-drift.
- `export` — markdown projections (Progress Overview / Next Batch / Mermaid).

Graph API (COD-021 — per [user-stories-graph.md §6]):
- `forward_chain(task_id)` — prerequisites of task_id (what must complete
  BEFORE it), via recursive CTE following blocks-edges.
- `reverse_chain(task_id)` — dependents of task_id (tasks unblocked AFTER it
  completes), via recursive CTE.
- `critical_path(plan_id)` — longest sequential chain in the plan
  (SQL CTE for depth computation + Python backtrack for path reconstruction).

Write API (ADO-201, RFC 26 §3.1 — ``sections.py``):
- `create_plan` — new plan; scope is unique per DB.
- `move_plan` — reorder plans of a project (``plan.rank``, RFC 36).
- `create_section` — new plan section; validated by `build_section`.
- `update_section` — change title/slug/doc_id; idempotent, `adopt=True`.
- `move_section` — reorder sections into a dense 0..n-1.
- `delete_section` — remove a section; non-empty only with `reassign_to`.

Stream plan (IDE-009 — ``stream.py``): the project's single plan for work
without an RFC, one section per product module.
- `ensure_stream_plan` / `ensure_module_section` — get or create; idempotent.
- `remove_module_sections` — drop a module's section when the module goes away.

Caller owns the transaction.
"""

from __future__ import annotations

from ._internals import build_section
from ._types import (
    ChainEntry,
    ChainEntryPayload,
    ChainLayout,
    ChainLevel,
    ChainNode,
    CriticalPathResult,
    DerivedStatus,
    ModuleHasTasksError,
    PlanAuditPayload,
    PlanAuditReport,
    PlanNotFoundError,
    PlanProgress,
    PlanProgressPayload,
    PlanSummaryPayload,
    ReadyBatch,
    SectionProgress,
    SectionProgressPayload,
    TaskNode,
    TaskNotFoundInPlanError,
    UnknownModuleError,
)
from .audit import audit
from .export import export, freeze_projection
from .graph import chain_layout, critical_path, forward_chain, reverse_chain
from .reads import (
    foreign_row_ids,
    get_by_scope,
    get_for_project,
    get_section_by_letter,
    list_for_project,
    list_plans_summary,
    list_sections,
    plan_scopes,
    progress_for_project,
    project_root_path,
    ready,
    ready_batch,
    recalc,
    recalc_for_project,
    require_plan_in_project,
    section_count_in_scopes,
    section_progress_for_project,
)
from .sections import (
    PlanAlreadyExistsError,
    SectionAlreadyExistsError,
    SectionHasTasksError,
    SectionNotFoundError,
    create_plan,
    create_section,
    delete_section,
    move_plan,
    move_section,
    update_section,
)
from .stream import (
    STREAM_SCOPE,
    ensure_module_section,
    ensure_stream_plan,
    remove_module_sections,
    require_module,
)

__all__ = [
    "STREAM_SCOPE",
    "ChainEntry",
    "ChainEntryPayload",
    "ChainLayout",
    "ChainLevel",
    "ChainNode",
    "CriticalPathResult",
    "DerivedStatus",
    "ModuleHasTasksError",
    "PlanAlreadyExistsError",
    "PlanAuditPayload",
    "PlanAuditReport",
    "PlanNotFoundError",
    "PlanProgress",
    "PlanProgressPayload",
    "PlanSummaryPayload",
    "ReadyBatch",
    "SectionAlreadyExistsError",
    "SectionHasTasksError",
    "SectionNotFoundError",
    "SectionProgress",
    "SectionProgressPayload",
    "TaskNode",
    "TaskNotFoundInPlanError",
    "UnknownModuleError",
    "audit",
    "build_section",
    "chain_layout",
    "create_plan",
    "create_section",
    "critical_path",
    "delete_section",
    "ensure_module_section",
    "ensure_stream_plan",
    "export",
    "foreign_row_ids",
    "forward_chain",
    "freeze_projection",
    "get_by_scope",
    "get_for_project",
    "get_section_by_letter",
    "list_for_project",
    "list_plans_summary",
    "list_sections",
    "move_plan",
    "move_section",
    "plan_scopes",
    "progress_for_project",
    "project_root_path",
    "ready",
    "ready_batch",
    "recalc",
    "recalc_for_project",
    "remove_module_sections",
    "require_module",
    "require_plan_in_project",
    "reverse_chain",
    "section_count_in_scopes",
    "section_progress_for_project",
    "update_section",
]
