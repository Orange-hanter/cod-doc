"""Task list + detail handlers."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, TypedDict

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy.orm import Session

from cod_doc.api.deps import ProjectDb, get_config, get_project, try_open_project_db
from cod_doc.api.web.assist_ui import SCREEN_TASKS_LEGACY, SCREEN_TASKS_LIST, assist_target
from cod_doc.api.web.assist_view import subject_sessions
from cod_doc.api.web.back_nav import back_nav, entity_labels
from cod_doc.api.web.pages.plans import ARCHIVED_PLAN_STATUSES
from cod_doc.api.web.peek import is_peek, peek_not_found
from cod_doc.api.web.sorting import (
    PRIORITY_RANK,
    SortKey,
    SortSpec,
    SortState,
    natural_key,
    rank_of,
    sort_state,
)
from cod_doc.api.web.task_detail import task_detail_context
from cod_doc.api.web.templates_env import templates
from cod_doc.config import Config
from cod_doc.core.project import TaskStatus as LegacyTaskStatus
from cod_doc.domain.entities import TaskStatus
from cod_doc.domain.ids import ProjectId
from cod_doc.services import plan_service as plans
from cod_doc.services import task_service as tasks
from cod_doc.services.plan_service import ChainNode

if TYPE_CHECKING:
    from datetime import datetime

    from cod_doc.domain.entities import Plan

router = APIRouter()


class TaskRow(TypedDict):
    """Строка доски; status/type/priority — str у чужого значения колонки."""

    task_id: str
    title: str
    status: str
    type: str
    type_glyph: str
    priority: str
    plan_id: int
    plan_scope: str
    section_letter: str
    section_title: str
    has_acceptance: bool
    has_description: bool
    blocked_reason: str
    created: datetime | None
    last_updated: datetime | None


class TaskDates(TypedDict):
    created: datetime | None
    last_updated: datetime | None


class ChainCard(ChainNode):
    type_glyph: str
    created: datetime | None
    last_updated: datetime | None


class ChainLane(TypedDict):
    level: int
    tasks: list[ChainCard]


class ChainView(TypedDict):
    scope: str
    levels: list[ChainLane]
    lanes: list[ChainLane]
    critical_path: list[str]
    critical_strip: list[str]
    ready_ids: set[str]
    edge_count: int
    task_count: int


class PlanChip(TypedDict):
    scope: str
    done: int
    total: int
    archived: bool


LEGACY_TASK_STATUS_OPTIONS = [s.value for s in LegacyTaskStatus]
LEGACY_PAGE_SIZE_DEFAULT = 100
LEGACY_PAGE_SIZE_MAX = 500

# Kanban columns in workflow order.  Each column collects multiple status
# aliases (e.g. legacy `pending` + new `todo`) under one bucket.
# Tuple: (column_key, display_label, icon, set_of_status_values).
_KANBAN_COLS: list[tuple[str, str, str, set[str]]] = [
    ("todo", "Todo", "○", {"backlog", "todo", "pending"}),
    ("in_progress", "In progress", "◐", {"in_progress", "in-progress"}),
    ("in_review", "In review", "◔", {"in_review"}),
    ("blocked", "Blocked", "✕", {"blocked"}),
    ("done", "Done", "●", {"done"}),
    ("cancelled", "Cancelled", "—", {"cancelled"}),
]

# WUI-013: порядок групп на доске — «что требует внимания» сверху. Бакеты те
# же, что в `_KANBAN_COLS`; меняется только порядок показа.
_BOARD_ORDER: tuple[str, ...] = (
    "in_progress",
    "in_review",
    "blocked",
    "todo",
    "done",
    "cancelled",
)

# Бакеты закрытых задач: скрыты по умолчанию (TSR-019), `?closed=1` показывает
# их свёрнутыми. Старый `?hide_closed=1` совпадает с умолчанием и не читается.
_CLOSED_COLS: frozenset[str] = frozenset({"done", "cancelled"})

# TSR-029: бакеты «идёт работа» — план с такой задачей стоит в основном ряду чипов.
_ACTIVE_COLS: frozenset[str] = frozenset({"in_progress", "in_review", "blocked"})

# WUI-013: сколько строк группы сервер кладёт в страницу (в orakul одна группа
# `done` — сотни задач, и рендерить их все ради свёрнутого списка незачем), и
# сколько отдаёт одной догрузкой `/tasks/rows`. Остальное — кнопка «ещё».
BOARD_VISIBLE_ROWS = 25
BOARD_PAGE_ROWS = 100

# Type-letter glyphs for compact task cards.
_TYPE_GLYPHS: dict[str, str] = {
    "feature": "F",
    "bug": "B",
    "refactor": "R",
    "test": "T",
    "docs": "D",
    "chore": "C",
}

# WUI-006: порядок карточек внутри колонки/уровня. Дефолт — приоритет, как
# было до сортировок. chain_layout дат не отдаёт — `_enrich_chain` берёт их
# из строк доски, иначе updated/created в цепочках молча сводились бы к ID.
TASK_SORT = SortSpec(
    keys={
        "priority": SortKey("priority", lambda r: rank_of(PRIORITY_RANK, r.get("priority"))),
        "id": SortKey("id", lambda r: natural_key(r["task_id"])),
        "updated": SortKey("updated", lambda r: r.get("last_updated"), desc_first=True),
        "created": SortKey("created", lambda r: r.get("created"), desc_first=True),
        "title": SortKey("title", lambda r: (r.get("title") or "").casefold()),
    },
    default="priority",
    tiebreak=lambda r: natural_key(r["task_id"]),
)


def _column_for(status: str) -> str | None:
    """Map a task status value to its kanban column key."""
    for key, _label, _icon, members in _KANBAN_COLS:
        if status in members:
            return key
    return None


def _is_closed(status: str) -> bool:
    return _column_for(status) in _CLOSED_COLS


def _board_keys(hide_closed: bool) -> list[str]:
    return [k for k in _BOARD_ORDER if not (hide_closed and k in _CLOSED_COLS)]


def _task_rows(
    session: Session, project_db_id: ProjectId, plans_models: list[Plan]
) -> list[TaskRow]:
    """Все задачи проекта плоскими строками для доски (общий источник страницы и `/tasks/rows`)."""
    scope_by_pid: dict[int, str] = {}
    sections_by_pid: dict[int, dict[int, dict[str, str]]] = {}
    for p in plans_models:
        if p.row_id is None:
            continue
        scope_by_pid[p.row_id] = p.scope
        sects = plans.list_sections(session, p.row_id, project_id=project_db_id)
        sections_by_pid[p.row_id] = {
            s.row_id: {"letter": s.letter or "", "title": s.title}
            for s in sects
            if s.row_id is not None
        }

    rows: list[TaskRow] = []
    for t in tasks.list_for_project(session, project_db_id):
        plan_scope = scope_by_pid.get(t.plan_id, "")
        empty: dict[str, str] = {}
        sect = sections_by_pid.get(t.plan_id, {}).get(t.section_id, empty)
        has_ac = bool(t.acceptance and t.acceptance.strip())
        has_desc = bool(t.description and t.description.strip())
        rows.append(
            {
                "task_id": t.task_id,
                "title": t.title,
                "status": str(t.status),
                "type": str(t.type),
                "type_glyph": _TYPE_GLYPHS.get(str(t.type), "?"),
                "priority": str(t.priority),
                "plan_id": t.plan_id,
                "plan_scope": plan_scope,
                "section_letter": sect.get("letter", ""),
                "section_title": sect.get("title", ""),
                "has_acceptance": has_ac,
                "has_description": has_desc,
                "blocked_reason": t.blocked_reason or "",
                "created": t.created,
                "last_updated": t.last_updated,
            }
        )
    return rows


def _bucket_rows(rows: list[TaskRow], key: str, plan: str | None, sort: SortState) -> list[TaskRow]:
    """Строки одного статусного бакета: фильтр плана, затем `?sort=`.

    Единственное место, где собирается порядок группы: страница и `/tasks/rows`
    идут через него, поэтому догруженные строки продолжают ту же очередь.
    """
    return sort.apply(
        r for r in rows if _column_for(r["status"]) == key and (not plan or r["plan_scope"] == plan)
    )


def _visible_lanes(levels: list[ChainLane]) -> list[ChainLane]:
    """Уровни цепочки без закрытых задач и без опустевших колонок.

    Чипы ↑/↓ ведут на якоря карточек, поэтому ссылки на скрытые карточки
    убираются вместе с ними.
    """
    closed = {t["task_id"] for lvl in levels for t in lvl["tasks"] if _is_closed(t["status"])}
    lanes: list[ChainLane] = []
    for lvl in levels:
        open_tasks: list[ChainCard] = [
            {
                **t,
                "prereq_ids": [i for i in t["prereq_ids"] if i not in closed],
                "dep_ids": [i for i in t["dep_ids"] if i not in closed],
            }
            for t in lvl["tasks"]
            if t["task_id"] not in closed
        ]
        if open_tasks:
            lanes.append({"level": lvl["level"], "tasks": open_tasks})
    return lanes


def _enrich_chain(
    session: Session,
    plan_id: int,
    scope: str,
    project_id: ProjectId,
    sort: SortState,
    dates: dict[str, TaskDates],
    *,
    hide_closed: bool,
) -> ChainView:
    """Wrap ``plan_service.chain_layout`` with display-only fields (scope label,
    type glyphs, dates for ``?sort=``) so the template stays free of computation.

    ``dates`` — ``task_id → {created, last_updated}`` из строк доски.
    ``lanes``/``critical_strip`` — то, что рисуется; ``levels`` и
    ``critical_path`` остаются полными, по ним считает шапка.
    """
    raw = plans.chain_layout(session, plan_id, project_id=project_id)
    levels: list[ChainLane] = []
    for lvl_bucket in raw["levels"]:
        cards: list[ChainCard] = []
        for t in lvl_bucket["tasks"]:
            seen = dates.get(t["task_id"], {"created": None, "last_updated": None})
            card: ChainCard = {**t, **seen, "type_glyph": _TYPE_GLYPHS.get(t["type"], "?")}
            cards.append(card)
        levels.append({"level": lvl_bucket["level"], "tasks": sort.apply(cards)})

    lanes = _visible_lanes(levels) if hide_closed else levels
    drawn = {t["task_id"] for lane in lanes for t in lane["tasks"]}
    return {
        "scope": scope,
        "levels": levels,
        "lanes": lanes,
        "critical_path": raw["critical_path"],
        "critical_strip": [i for i in raw["critical_path"] if not hide_closed or i in drawn],
        "ready_ids": raw["ready_ids"],
        "edge_count": raw["edge_count"],
        "task_count": raw["task_count"],
    }


def _plan_chip_groups(
    plan_list: list[PlanChip], rows: list[TaskRow], selected: str | None
) -> dict[str, list[PlanChip]]:
    """TSR-029: чипы планов по группам — ряд, «Ещё», «Архив».

    В ряду планы с задачей в работе; нет таких вовсе — все открытые. Выбранный
    `?plan=` стоит в ряду из любой группы, в своей не дублируется.
    """
    open_plans = [p for p in plan_list if not p["archived"]]
    active = {r["plan_scope"] for r in rows if _column_for(r["status"]) in _ACTIVE_COLS}
    in_row = {p["scope"] for p in open_plans if p["scope"] in active} or {
        p["scope"] for p in open_plans
    }
    if selected:
        in_row.add(selected)
    return {
        "plans": [p for p in plan_list if p["scope"] in in_row],
        "more_plans": [p for p in open_plans if p["scope"] not in in_row],
        "archived_plans": [p for p in plan_list if p["archived"] and p["scope"] not in in_row],
    }


@router.get("/p/{slug}/tasks", response_class=HTMLResponse)
def tasks_list(
    request: Request,
    slug: str,
    plan: str | None = None,
    status: str | None = None,
    view: str = "board",
    closed: str = "",
) -> HTMLResponse:
    """Task list with two layout modes:

    * ``?view=board`` (default) — kanban board grouped by status.
    * ``?view=chains`` — dependency-graph view: tasks arranged in topological
      levels per plan, critical path highlighted, ready set marked.

    ``?plan=<scope>`` restricts the rendering to one plan. ``?status=<value>``
    in board mode highlights the matching column. TSR-019: done/cancelled tasks
    are hidden from both layouts unless ``?closed=1`` (or ``?status=`` names a
    closed bucket); header stats count open tasks. Plans with no work left
    (derived ``done``/``empty``) go to the «Архив» chip group. TSR-029: the chip
    row holds plans with in_progress/in_review/blocked tasks; other open plans
    go to the «Ещё» group (the row falls back to all open plans when none is active).
    """
    proj = get_project(slug)
    if view not in ("board", "chains"):
        view = "board"
    sort = sort_state(request, TASK_SORT)

    status_filter: TaskStatus | None = None
    status_invalid = False
    if status:
        try:
            status_filter = TaskStatus(status)
        except ValueError:
            status_invalid = True
    show_closed = closed == "1" or (status_filter is not None and _is_closed(status_filter.value))
    hide = not show_closed

    all_rows: list[TaskRow] = []
    plan_list: list[PlanChip] = []
    chains: list[ChainView] = []
    db_available = False
    with try_open_project_db(slug) as (session, project_db_id):
        if session is not None and project_db_id is not None:
            db_available = True

            plans_models = plans.list_for_project(session, project_db_id)
            progress_map = plans.recalc_for_project(session, project_db_id)
            all_rows = _task_rows(session, project_db_id, plans_models)
            for p in plans_models:
                if p.row_id is None:
                    continue
                prog = progress_map.get(p.row_id)
                plan_list.append(
                    {
                        "scope": p.scope,
                        "done": prog.done if prog else 0,
                        "total": prog.total if prog else 0,
                        # Работы в плане не осталось — чип уходит в «Архив».
                        "archived": prog is None or prog.status in ARCHIVED_PLAN_STATUSES,
                    }
                )

            # Compute per-plan chain data only when the chains view is requested
            # (it issues one extra recursive CTE per plan for critical_path).
            if view == "chains":
                dates: dict[str, TaskDates] = {
                    r["task_id"]: {"created": r["created"], "last_updated": r["last_updated"]}
                    for r in all_rows
                }
                for p in plans_models:
                    if p.row_id is None:
                        continue
                    if plan and p.scope != plan:
                        continue
                    chain = _enrich_chain(
                        session,
                        p.row_id,
                        p.scope,
                        project_db_id,
                        sort,
                        dates,
                        hide_closed=hide,
                    )
                    if chain["lanes"]:
                        chains.append(chain)

    # Apply plan filter (if any).  Plan filter is by scope string.
    rows = all_rows
    if plan:
        rows = [r for r in rows if r["plan_scope"] == plan]

    # Stats are computed on the (plan-filtered) row set; TSR-019: the header
    # counts open tasks, closed ones are only «закрыто X из Y».
    closed_count = sum(1 for r in rows if _is_closed(r["status"]))
    stats = {
        "total": len(rows),
        "open": len(rows) - closed_count,
        "closed": closed_count,
        "in_progress": sum(1 for r in rows if r["status"] in ("in_progress", "in-progress")),
        "blocked": sum(1 for r in rows if r["status"] == "blocked"),
        "in_review": sum(1 for r in rows if r["status"] == "in_review"),
        "missing_ac": sum(
            1 for r in rows if not r["has_acceptance"] and not _is_closed(r["status"])
        ),
        "critical_open": sum(
            1 for r in rows if r["priority"] == "critical" and not _is_closed(r["status"])
        ),
    }

    # Группы доски в порядке `_BOARD_ORDER`; пустые не показываем. Счётчик —
    # полный размер бакета, строк в странице — не больше BOARD_VISIBLE_ROWS.
    meta = {key: (label, icon, members) for key, label, icon, members in _KANBAN_COLS}
    columns: list[dict[str, object]] = []
    shown = 0
    for key in _board_keys(hide):
        label, icon, members = meta[key]
        col_tasks = _bucket_rows(rows, key, None, sort)
        if not col_tasks:
            continue
        visible = col_tasks[:BOARD_VISIBLE_ROWS]
        shown += len(visible)
        highlighted = status_filter is not None and status_filter.value in members
        columns.append(
            {
                "key": key,
                "label": label,
                "icon": icon,
                "count": len(col_tasks),
                "tasks": visible,
                "remaining": len(col_tasks) - len(visible),
                # Done/Cancelled свёрнуты — их меньше всего сканируют; группа
                # из `?status=` открыта всегда.
                "open": highlighted or key not in _CLOSED_COLS,
                "highlighted": highlighted,
            }
        )

    plan_list.sort(key=lambda p: p["scope"])
    legacy_count = len(proj.get_tasks())
    return templates.TemplateResponse(
        request,
        "project/tasks_list.html",
        {
            "assist_target": assist_target(screen=SCREEN_TASKS_LIST),
            "project": {"name": proj.entry.name},
            "shown": shown,
            "columns": columns,
            "chains": chains,
            "view": view,
            "stats": stats,
            **_plan_chip_groups(plan_list, all_rows, plan),
            "selected_plan": plan or "",
            "show_closed": show_closed,
            "db_available": db_available,
            "status_filter": status_filter.value if status_filter else "",
            "status_invalid": status_invalid,
            # TSR-028: переключатель закрытых держит подсветку колонки. Закрытый
            # бакет в `?status=` сам включает показ закрытых — «Скрыть» с ним не сработал бы.
            "toggle_status": (
                status_filter.value if status_filter and not _is_closed(status_filter.value) else ""
            ),
            "legacy_count": legacy_count,
            "sort": sort,
        },
    )


@router.get("/p/{slug}/tasks/rows", response_class=HTMLResponse)
def tasks_rows(
    request: Request,
    slug: str,
    group: str,
    offset: int = 0,
    plan: str | None = None,
    closed: str = "",
) -> HTMLResponse:
    """WUI-013: следующая порция строк группы доски (htmx, `hx-swap="outerHTML"` кнопки «ещё»).

    Фильтр плана и порядок те же, что у страницы, — оба идут через
    `_bucket_rows`. Отдаёт до BOARD_PAGE_ROWS строк и новую кнопку, если
    в группе что-то осталось.
    """
    get_project(slug)
    if group not in _BOARD_ORDER:
        raise HTTPException(status_code=404, detail=f"Unknown group: {group}")
    offset = max(offset, 0)
    sort = sort_state(request, TASK_SORT)

    rows: list[TaskRow] = []
    with try_open_project_db(slug) as (session, project_db_id):
        if session is not None and project_db_id is not None:
            rows = _task_rows(
                session, project_db_id, plans.list_for_project(session, project_db_id)
            )
    bucket = _bucket_rows(rows, group, plan, sort)
    page = bucket[offset : offset + BOARD_PAGE_ROWS]
    next_offset = offset + len(page)
    return templates.TemplateResponse(
        request,
        "_frag/task_rows.html",
        {
            "project": {"name": slug},
            "tasks": page,
            "group": group,
            "total": len(bucket),
            "next_offset": next_offset,
            "remaining": len(bucket) - next_offset,
            "selected_plan": plan or "",
            # TSR-028: закрытая группа видна только при показе закрытых — её «ещё» несёт closed=1.
            "show_closed": closed == "1" or group in _CLOSED_COLS,
            "sort": sort,
        },
    )


@router.post("/p/{slug}/tasks/audit", response_class=HTMLResponse)
def tasks_audit(
    request: Request,
    slug: str,
) -> HTMLResponse:
    """Run AI consistency audit over all project tasks.

    Checks: missing descriptions/acceptance, stuck blocked tasks, sequencing
    gaps, orphaned tasks, priority inconsistencies. Caches to task_audit.json.
    """
    from cod_doc.services.ai_text import AIBackendError, _call_lite_raw

    proj = get_project(slug)
    cfg = get_config()

    all_tasks_data: list[dict[str, object]] = []
    with try_open_project_db(slug) as (session, project_db_id):
        if session is None or project_db_id is None:
            return templates.TemplateResponse(
                request,
                "_frag/task_audit.html",
                {
                    "project": {"name": slug},
                    "audit": {"error": "Database not available for this project."},
                },
            )
        for t in tasks.list_for_project(session, project_db_id):
            all_tasks_data.append(
                {
                    "task_id": t.task_id,
                    "title": t.title,
                    "status": str(t.status),
                    "type": str(t.type),
                    "priority": str(t.priority),
                    "plan_id": t.plan_id,
                    "section_id": t.section_id,
                    "has_description": bool(t.description and t.description.strip()),
                    "has_acceptance": bool(t.acceptance and t.acceptance.strip()),
                    "blocked_reason": t.blocked_reason or "",
                }
            )

    tasks_json = json.dumps(all_tasks_data, ensure_ascii=False)
    prompt = (
        "You are a senior project manager auditing a task list for an engineering team.\n\n"
        f"Task list (JSON):\n{tasks_json}\n\n"
        "Analyze all tasks and return a JSON object with these exact fields:\n"
        "{\n"
        '  "summary": "2-3 sentence overall assessment",\n'
        '  "score": 7,\n'
        '  "issues": [\n'
        '    {"severity": "critical|warning|info", "category": "short label",\n'
        '     "message": "concrete description", "task_ids": ["T-001", ...]}\n'
        "  ],\n"
        '  "recommendations": ["actionable step", ...],\n'
        '  "strengths": ["positive observation", ...]\n'
        "}\n\n"
        "Check for: missing descriptions or acceptance criteria; tasks stuck as "
        "'blocked' with no blocked_reason; 'in_progress' tasks that look stale; "
        "sequencing issues (high-priority tasks that may depend on lower-priority "
        "ones); plan/section distribution imbalances; duplicate or vague titles; "
        "any obvious coverage gaps.\n"
        "Max 8 issues, 5 recommendations, 4 strengths. "
        "Respond ONLY with valid JSON, no markdown fences."
    )

    audit_path = proj.entry.cod_doc_dir / "task_audit.json"
    try:
        raw = _call_lite_raw(prompt, cfg, max_tokens=2048).strip()
        if raw.startswith("```"):
            raw_lines = raw.splitlines()
            raw = "\n".join(raw_lines[1:-1] if raw_lines[-1].strip() == "```" else raw_lines[1:])
        data = json.loads(raw)
        audit = {
            "summary": str(data.get("summary", "")),
            "score": int(data.get("score", 0)),
            "issues": [
                {
                    "severity": str(i.get("severity", "info")),
                    "category": str(i.get("category", "")),
                    "message": str(i.get("message", "")),
                    "task_ids": [str(x) for x in i.get("task_ids", [])],
                }
                for i in data.get("issues", [])
            ][:8],
            "recommendations": [str(x) for x in data.get("recommendations", [])][:5],
            "strengths": [str(x) for x in data.get("strengths", [])][:4],
            "generated_at": __import__("datetime")
            .datetime.now(__import__("datetime").UTC)
            .isoformat(),
            "task_count": len(all_tasks_data),
        }
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2))
    except (AIBackendError, json.JSONDecodeError, Exception) as exc:
        audit = {
            "summary": "",
            "score": 0,
            "issues": [],
            "recommendations": [],
            "strengths": [],
            "generated_at": "",
            "task_count": len(all_tasks_data),
            "error": str(exc),
        }

    return templates.TemplateResponse(
        request,
        "_frag/task_audit.html",
        {"project": {"name": proj.entry.name}, "audit": audit},
    )


@router.get("/p/{slug}/tasks/legacy", response_class=HTMLResponse)
def tasks_legacy_list(
    request: Request,
    slug: str,
    status: str | None = None,
    limit: int = LEGACY_PAGE_SIZE_DEFAULT,
    offset: int = 0,
) -> HTMLResponse:
    """Render legacy YAML-stored tasks (.cod-doc/tasks.yaml) — paginated.

    These predate the DB schema and remain visible in the UI so importers
    and audits can see what is still un-migrated.
    """
    proj = get_project(slug)

    status_filter: LegacyTaskStatus | None = None
    status_invalid = False
    if status:
        try:
            status_filter = LegacyTaskStatus(status)
        except ValueError:
            status_invalid = True

    limit = max(1, min(limit, LEGACY_PAGE_SIZE_MAX))
    offset = max(0, offset)

    all_tasks = proj.get_tasks(status_filter)
    total = len(all_tasks)
    page = all_tasks[offset : offset + limit]

    rows: list[dict[str, object]] = []
    for t in page:
        rows.append(
            {
                "id": t.id,
                "title": t.title,
                "status": t.status.value,
                "priority": t.priority,
                "updated": t.updated,
            }
        )

    return templates.TemplateResponse(
        request,
        "project/tasks_legacy_list.html",
        {
            "assist_target": assist_target(screen=SCREEN_TASKS_LEGACY),
            "project": {"name": proj.entry.name},
            "tasks": rows,
            "total": total,
            "limit": limit,
            "offset": offset,
            "status_filter": status_filter.value if status_filter else "",
            "status_invalid": status_invalid,
            "legacy_status_options": LEGACY_TASK_STATUS_OPTIONS,
        },
    )


@router.post("/p/{slug}/tasks/legacy/import")
async def legacy_tasks_import(
    request: Request,
    slug: str,
    db: ProjectDb,
    dry_run: bool = Query(default=False),
) -> JSONResponse:
    """PCA-410 / WEB-031: Migrate (or preview) legacy YAML tasks → DB.

    With ``?dry_run=true`` the session is rolled back and a diff is returned
    without writing anything.  Without it, tasks are committed.

    WEB-031: progress is streamed live over the project WebSocket
    (``/ws/projects/{slug}``) as ``import.started`` → ``import.progress`` (one
    per entry) → ``import.completed`` events, so a browser can show a live
    import bar instead of waiting for the final JSON.

    Returns JSON:
    ``{"imported": N, "skipped": N, "errors": [...], "plan_scope": "...", "dry_run": bool}``
    """
    import asyncio

    from starlette.concurrency import run_in_threadpool

    from cod_doc.services import event_bus, restate_importer

    proj = get_project(slug)
    session, project_db_id = db

    yaml_path = proj.entry.cod_doc_dir / "tasks.yaml"
    if not yaml_path.exists():
        archived = proj.entry.cod_doc_dir / "tasks.archived.yaml"
        if archived.exists():
            raise HTTPException(409, "tasks.yaml already archived — legacy tasks already migrated")
        raise HTTPException(404, "tasks.yaml not found in .cod-doc/")

    loop = asyncio.get_running_loop()

    def on_progress(done: int, total: int, label: str) -> None:
        # Called from the import worker thread — hop back onto the event loop
        # so the publish reaches WebSocket subscribers.
        asyncio.run_coroutine_threadsafe(
            event_bus.publish(
                slug, "import.progress", {"done": done, "total": total, "task": label}
            ),
            loop,
        )

    await event_bus.publish(slug, "import.started", {"dry_run": dry_run})
    summary = await run_in_threadpool(
        restate_importer.import_legacy_tasks,
        session,
        yaml_path=yaml_path,
        project_id=project_db_id,
        author="human:web",
        progress=on_progress,
    )

    if dry_run:
        session.rollback()
    else:
        session.commit()

    result = summary.to_dict()
    result["dry_run"] = dry_run
    await event_bus.publish(slug, "import.completed", result)
    return JSONResponse(result)


@router.post("/p/{slug}/tasks/legacy/archive")
def legacy_tasks_archive(
    request: Request,
    slug: str,
) -> JSONResponse:
    """PCA-410: Rename tasks.yaml → tasks.archived.yaml to mark as archived.

    Idempotent: if already archived returns 200 with archived=true.
    """
    proj = get_project(slug)
    yaml_path = proj.entry.cod_doc_dir / "tasks.yaml"
    archived_path = proj.entry.cod_doc_dir / "tasks.archived.yaml"

    if archived_path.exists():
        return JSONResponse({"archived": True, "message": "Already archived"})

    if not yaml_path.exists():
        raise HTTPException(404, "tasks.yaml not found")

    yaml_path.rename(archived_path)
    return JSONResponse({"archived": True, "path": str(archived_path)})


@router.get("/p/{slug}/tasks/{task_id}", response_class=HTMLResponse)
def task_show(
    request: Request,
    slug: str,
    task_id: str,
    db: ProjectDb,
) -> HTMLResponse:
    """Task detail: header + description + acceptance + chains + revisions.

    `?peek=1` (WUI-001) отдаёт то же тело фрагментом для шторки.
    """
    proj = get_project(slug)
    session, project_db_id = db

    task = tasks.get(session, task_id, project_id=project_db_id)
    if task is None:
        if is_peek(request):
            return peek_not_found(request, message=f"Задача не найдена: {task_id}")
        raise HTTPException(404, f"Задача не найдена: {task_id}")

    context = {
        "project": {"name": proj.entry.name},
        **task_detail_context(
            session,
            project_db_id,
            task,
            repo_url=Config.project_repo_url(proj.entry.name),
            slug=proj.entry.name,
            project_root=proj.entry.root,
        ),
    }
    if is_peek(request):
        return templates.TemplateResponse(request, "_frag/peek_task.html", context)
    # ADO-149: соседи — задачи плана в порядке страницы плана.
    plan_order = (
        [t.task_id for t in tasks.list_for_plan(session, task.plan_id, project_id=project_db_id)]
        if task.plan_id is not None
        else []
    )
    context["nav"] = back_nav(
        request,
        proj.entry.name,
        tab="tasks",
        order=plan_order,
        current=task.task_id,
        href=lambda key: f"/p/{proj.entry.name}/tasks/{key}",
        entity_label=entity_labels(session, project_db_id),
    )
    context["assist_target"] = assist_target("task", task.task_id, title=task.title)
    context["assist_sessions"] = subject_sessions(
        request, session, project_db_id, slug, "task", task.task_id
    )
    return templates.TemplateResponse(request, "project/task_show.html", context)
