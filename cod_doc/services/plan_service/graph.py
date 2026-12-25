"""Graph queries — forward_chain / reverse_chain / critical_path (COD-021).

SQL recursive CTE templates.

Dependency semantics: (from_task_id=B, to_task_id=A, kind='blocks')
means A must complete before B. Execution-order edges: A → B.

forward_chain(X): what must complete BEFORE X.
  Start at X, follow from→to edges (i.e. d.to_task_id).
  Each hop moves to a prerequisite.

reverse_chain(X): what X unblocks (dependents).
  Start at X, follow to→from edges (i.e. d.from_task_id).
  Each hop moves to a task that depends on X.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select, text

from cod_doc.domain.entities import TaskStatus, canonical_task_status
from cod_doc.infra.models import DependencyModel, TaskModel
from cod_doc.infra.repositories.base import require_int_project_id
from cod_doc.services.task_status_machine import is_terminal

from ._internals import _require_plan
from ._types import ChainEntry, CriticalPathResult, TaskNotFoundInPlanError

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

    from ._types import ChainLayout, ChainLevel, ChainNode, TaskNode


# Каждый шаг рекурсии, а не только якорь, остаётся в проекте: ``task_service``
# кросс-проектных блокеров не создаёт, но ребро из испорченной или слитой
# hub-БД не должно выводить цепочку в чужой проект (STO-030).
# UNION и потолок глубины (число задач проекта ≥ длины кратчайшего пути) —
# чтобы цикл зависимостей не крутил рекурсию бесконечно.
_FORWARD_CHAIN_SQL = text("""
WITH RECURSIVE chain(row_id, depth) AS (
    SELECT t.row_id, 0
    FROM task t
    WHERE t.project_id = :project_id AND t.task_id = :task_id
  UNION
    SELECT d.to_task_id, chain.depth + 1
    FROM chain
    JOIN dependency d
      ON d.from_task_id = chain.row_id
     AND d.kind = 'blocks'
    JOIN task nxt
      ON nxt.row_id = d.to_task_id
     AND nxt.project_id = :project_id
    WHERE chain.depth < (SELECT COUNT(*) FROM task WHERE project_id = :project_id)
)
SELECT DISTINCT t.row_id, t.task_id, t.title, t.status, MIN(chain.depth) AS depth
FROM chain
JOIN task t ON t.row_id = chain.row_id
WHERE chain.row_id != (
    SELECT row_id FROM task WHERE project_id = :project_id AND task_id = :task_id
)
GROUP BY t.row_id, t.task_id, t.title, t.status
ORDER BY depth
""")

_REVERSE_CHAIN_SQL = text("""
WITH RECURSIVE chain(row_id, depth) AS (
    SELECT t.row_id, 0
    FROM task t
    WHERE t.project_id = :project_id AND t.task_id = :task_id
  UNION
    SELECT d.from_task_id, chain.depth + 1
    FROM chain
    JOIN dependency d
      ON d.to_task_id = chain.row_id
     AND d.kind = 'blocks'
    JOIN task nxt
      ON nxt.row_id = d.from_task_id
     AND nxt.project_id = :project_id
    WHERE chain.depth < (SELECT COUNT(*) FROM task WHERE project_id = :project_id)
)
SELECT DISTINCT t.row_id, t.task_id, t.title, t.status, MIN(chain.depth) AS depth
FROM chain
JOIN task t ON t.row_id = chain.row_id
WHERE chain.row_id != (
    SELECT row_id FROM task WHERE project_id = :project_id AND task_id = :task_id
)
GROUP BY t.row_id, t.task_id, t.title, t.status
ORDER BY depth
""")


def forward_chain(session: Session, task_id: str, *, project_id: ProjectId) -> list[ChainEntry]:
    """Prerequisites of *task_id*: tasks that must complete BEFORE it.

    Follows `blocks`-edges transitively. Ordered by depth (depth=1 = direct
    prerequisite). Raises `TaskNotFoundInPlanError` if task_id unknown.
    Per [user-stories-graph.md §6]: ``cod-doc graph forward <task_id>``.
    """
    # STO-030: task_id уникален в проекте — старт цепочки берётся из своего.
    require_int_project_id(project_id)
    row = session.execute(
        select(TaskModel.row_id).where(
            TaskModel.project_id == project_id, TaskModel.task_id == task_id
        )
    ).scalar_one_or_none()
    if row is None:
        raise TaskNotFoundInPlanError(task_id)

    rows = session.execute(_FORWARD_CHAIN_SQL, {"project_id": project_id, "task_id": task_id}).all()
    return [
        ChainEntry(
            task_id=r[1],
            title=r[2],
            status=TaskStatus(r[3]),
            depth=r[4],
        )
        for r in rows
    ]


def reverse_chain(session: Session, task_id: str, *, project_id: ProjectId) -> list[ChainEntry]:
    """Dependents of *task_id*: tasks unblocked when it completes.

    Follows `blocks`-edges transitively in the reverse direction. Depth=1 =
    directly blocked. Raises `TaskNotFoundInPlanError` if task_id unknown.
    Per [user-stories-graph.md §6]: ``cod-doc graph reverse <task_id>``.
    """
    # STO-030: task_id уникален в проекте — старт цепочки берётся из своего.
    require_int_project_id(project_id)
    row = session.execute(
        select(TaskModel.row_id).where(
            TaskModel.project_id == project_id, TaskModel.task_id == task_id
        )
    ).scalar_one_or_none()
    if row is None:
        raise TaskNotFoundInPlanError(task_id)

    rows = session.execute(_REVERSE_CHAIN_SQL, {"project_id": project_id, "task_id": task_id}).all()
    return [
        ChainEntry(
            task_id=r[1],
            title=r[2],
            status=TaskStatus(r[3]),
            depth=r[4],
        )
        for r in rows
    ]


def chain_layout(session: Session, plan_id: int, *, project_id: ProjectId) -> ChainLayout:
    """Topological-level layout of a plan's task graph (COD-021 follow-up).

    Returns ``{"levels", "critical_path", "ready_ids", "edge_count",
    "task_count", "max_level"}``:

    * ``levels`` — list of ``{"level": int, "tasks": [TaskNode]}`` in increasing
      depth order.  Each ``TaskNode`` is a flat dict carrying ``task_id``,
      ``title``, ``status``, ``priority``, ``type``, ``has_acceptance``,
      ``blocked_reason``, ``prereq_ids`` (tasks that must finish first),
      ``dep_ids`` (tasks this one unblocks), and the booleans ``is_critical``,
      ``is_ready``.
    * ``critical_path`` — ordered list of task_ids on the longest blocks-chain.
    * ``ready_ids`` — set of task_ids startable right now: status in the
      ``todo`` equivalence class and every prerequisite closed (``done`` or
      ``cancelled``), ``blocked_reason`` пуст (ADO-225) — тот же критерий,
      что у view ``ready_tasks``.

      Одно расхождение с view остаётся, и оно здесь по построению: рёбра
      ниже отбираются внутри одного плана, а view смотрит на все. Задача,
      заблокированная задачей из другого плана, попадёт в ``ready_ids``,
      но не в ``plan_ready`` / ``task_next_ready`` / ``agent_pick``.
      Cross-plan рёбра создаются штатно — ``task_service.create``
      резолвит ``blocked_by`` по ``task_id`` без проверки плана.

    Level 0 = sources (no prereqs in this plan).  Level N = tasks whose deepest
    prereq sits at level N-1.  Tasks involved in cycles get pushed past the
    deepest computed level so the layout still renders without aborting.
    """
    _require_plan(session, plan_id, project_id)

    task_rows = session.execute(
        select(
            TaskModel.row_id,
            TaskModel.task_id,
            TaskModel.title,
            TaskModel.status,
            TaskModel.priority,
            TaskModel.type,
            TaskModel.section_id,
            TaskModel.acceptance,
            TaskModel.blocked_reason,
        ).where(TaskModel.plan_id == plan_id, TaskModel.project_id == project_id)
    ).all()

    if not task_rows:
        return {
            "levels": [],
            "critical_path": [],
            "ready_ids": set(),
            "edge_count": 0,
            "task_count": 0,
            "max_level": 0,
        }

    by_rid: dict[int, TaskNode] = {}
    for r in task_rows:
        by_rid[r[0]] = {
            "row_id": r[0],
            "task_id": r[1],
            "title": r[2],
            "status": r[3],
            "priority": r[4],
            "type": r[5],
            "section_id": r[6],
            "has_acceptance": bool(r[7] and r[7].strip()),
            "blocked_reason": r[8] or "",
        }

    rids = list(by_rid.keys())

    # Load blocks edges within this plan and invert into prereq/dependent maps.
    # Per file header semantics: (from=B, to=A) ⇒ A is a prereq of B.
    dep_rows = session.execute(
        select(DependencyModel.from_task_id, DependencyModel.to_task_id).where(
            DependencyModel.kind == "blocks",
            DependencyModel.from_task_id.in_(rids),
            DependencyModel.to_task_id.in_(rids),
        )
    ).all()

    prereqs: dict[int, list[int]] = {rid: [] for rid in rids}
    deps: dict[int, list[int]] = {rid: [] for rid in rids}
    for blocked_rid, blocker_rid in dep_rows:
        prereqs[blocked_rid].append(blocker_rid)
        deps[blocker_rid].append(blocked_rid)

    # Iterative longest-path level assignment.
    level: dict[int, int] = {rid: 0 for rid in rids if not prereqs[rid]}
    for _ in range(len(rids) + 1):
        changed = False
        for rid in rids:
            if not all(p in level for p in prereqs[rid]):
                continue
            new_level = max((level[p] for p in prereqs[rid]), default=-1) + 1
            if rid not in level or level[rid] < new_level:
                level[rid] = new_level
                changed = True
        if not changed:
            break

    # Stragglers (cycle members) get pushed past the deepest computed level.
    max_assigned = max(level.values(), default=0)
    for rid in rids:
        if rid not in level:
            max_assigned += 1
            level[rid] = max_assigned

    cp = critical_path(session, plan_id, project_id=project_id)
    critical_ids: set[str] = set(cp.task_ids)

    # ADO-078: «готова к старту» = тот же критерий, что у view `ready_tasks`
    # (статус в классе `todo` и все пререквизиты закрыты). Прежний предикат
    # «не done» врал в обе стороны: задача в явном статусе `blocked` попадала
    # в готовые, а пререквизит в `cancelled` не засчитывался закрытым и держал
    # зависимых вечно. На боевой БД Restate это было 9 и 4 задачи.
    ready_ids: set[str] = set()
    for rid, info in by_rid.items():
        if canonical_task_status(info["status"]) != TaskStatus.TODO.value:
            continue
        # ADO-225: внешний блокер держит задачу так же, как во view ready_tasks.
        if info["blocked_reason"]:
            continue
        if all(is_terminal(by_rid[p]["status"]) for p in prereqs[rid]):
            ready_ids.add(info["task_id"])

    by_level: dict[int, list[ChainNode]] = {}
    for rid, info in by_rid.items():
        lvl = level[rid]
        by_level.setdefault(lvl, []).append(
            {
                **info,
                "is_critical": info["task_id"] in critical_ids,
                "is_ready": info["task_id"] in ready_ids,
                "prereq_ids": sorted(by_rid[p]["task_id"] for p in prereqs[rid]),
                "dep_ids": sorted(by_rid[d]["task_id"] for d in deps[rid]),
            }
        )

    levels: list[ChainLevel] = []
    for lvl in sorted(by_level.keys()):
        levels.append({"level": lvl, "tasks": by_level[lvl]})

    return {
        "levels": levels,
        "critical_path": cp.task_ids,
        "ready_ids": ready_ids,
        "edge_count": len(dep_rows),
        "task_count": len(rids),
        "max_level": max(level.values(), default=0),
    }


def _longest_depths(prereqs: dict[int, list[int]]) -> dict[int, int]:
    """Глубина длиннейшей цепочки пререквизитов для каждой задачи — проходом Кана.

    Задачи цикла и всё, что зависит от них, глубины не получают: прежний
    рекурсивный CTE ходил по циклу бесконечно, а путь через цикл не конечен.
    """
    dependents: dict[int, list[int]] = {rid: [] for rid in prereqs}
    for blocked, blockers in prereqs.items():
        for blocker in blockers:
            dependents[blocker].append(blocked)
    pending = {rid: len(blockers) for rid, blockers in prereqs.items()}
    best = dict.fromkeys(prereqs, 0)
    queue = [rid for rid, n in pending.items() if n == 0]
    depths: dict[int, int] = {}
    while queue:
        rid = queue.pop()
        depths[rid] = best[rid]
        for dep in dependents[rid]:
            best[dep] = max(best[dep], best[rid] + 1)
            pending[dep] -= 1
            if pending[dep] == 0:
                queue.append(dep)
    return depths


def critical_path(session: Session, plan_id: int, *, project_id: ProjectId) -> CriticalPathResult:
    """Longest sequential `blocks`-chain in the plan.

    Computes the maximum prerequisite-chain depth for every task (Kahn's
    order, ``_longest_depths``), then backtracks from the deepest task through its highest-depth
    predecessor to reconstruct the critical path in execution order.

    Returns `CriticalPathResult` with `task_ids` (ordered source→sink),
    `chain` (list of ChainEntry with depth metadata), and `length` (task count).
    An empty plan returns length=0, task_ids=[].

    ``project_id`` обязателен (AFT-023): ``plan_id`` — row_id на всю hub-БД.
    """
    _require_plan(session, plan_id, project_id)

    # Load full task info for the plan — только задачи проекта плана: чужая
    # с plan_id нашего плана (легаси-данные) иначе выбиралась истоком в ветке
    # «все задачи независимы» (min по task_id), как и в audit/chain_layout.
    task_rows = session.execute(
        select(TaskModel.row_id, TaskModel.task_id, TaskModel.title, TaskModel.status).where(
            TaskModel.plan_id == plan_id, TaskModel.project_id == project_id
        )
    ).all()
    info: dict[int, tuple[str, str, str]] = {r[0]: (r[1], r[2], r[3]) for r in task_rows}

    # Load blocks-edges within the plan.
    plan_rids = list(info.keys())
    prereqs: dict[int, list[int]] = {rid: [] for rid in plan_rids}  # rid→[its prerequisite rids]
    if plan_rids:
        dep_rows = session.execute(
            select(DependencyModel.from_task_id, DependencyModel.to_task_id).where(
                DependencyModel.kind == "blocks",
                DependencyModel.from_task_id.in_(plan_rids),
                DependencyModel.to_task_id.in_(plan_rids),
            )
        ).all()
        for blocked, blocker in dep_rows:
            prereqs[blocked].append(blocker)

    depth_map = _longest_depths(prereqs)
    if not depth_map:
        return CriticalPathResult(plan_id=plan_id, task_ids=[], chain=[], length=0)

    # The critical path endpoint: task with the greatest max_depth.
    sink_rid = max(sorted(depth_map), key=depth_map.__getitem__)
    sink_depth = depth_map[sink_rid]

    if sink_depth == 0:
        # All tasks are independent sources; critical path is length-1 (pick first alphabetically).
        source_rid = min(depth_map, key=lambda r: info[r][0])
        task_id, title, status = info[source_rid]
        return CriticalPathResult(
            plan_id=plan_id,
            task_ids=[task_id],
            chain=[ChainEntry(task_id=task_id, title=title, status=TaskStatus(status), depth=0)],
            length=1,
        )

    # Backtrack: from sink, greedily pick the predecessor with depth == current_depth - 1.
    path_rids: list[int] = [sink_rid]
    current = sink_rid
    while depth_map.get(current, 0) > 0:
        best = None
        for prereq_rid in prereqs[current]:
            if prereq_rid not in depth_map:
                continue
            if depth_map[prereq_rid] == depth_map[current] - 1 and (
                best is None or info[prereq_rid][0] < info[best][0]
            ):
                best = prereq_rid
        if best is None:
            break
        path_rids.append(best)
        current = best

    path_rids.reverse()  # source → sink order

    chain = []
    for depth_idx, rid in enumerate(path_rids):
        task_id, title, status = info[rid]
        chain.append(
            ChainEntry(
                task_id=task_id,
                title=title,
                status=TaskStatus(status),
                depth=depth_idx,
            )
        )

    return CriticalPathResult(
        plan_id=plan_id,
        task_ids=[e.task_id for e in chain],
        chain=chain,
        length=len(chain),
    )
