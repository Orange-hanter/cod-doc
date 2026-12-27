"""Таймлайн проекта: когда над задачами работали и когда дойдёт очередь (COR-055).

Соединяет два слоя RFC 36 §3.1 — факт и прогноз — для графика, MCP и CLI:

- **факт** — отрезки в статусе ``in_progress`` по журналу переходов
  (``metrics_service.status_transitions``). Не ``created → completed_at``: та
  полоса мерит ожидание в очереди (на живой БД cod-doc 2026-12-27 медиана 27 ч
  против 0,7 ч работы);
- **прогноз** — ``roadmap_service``: p50/p85 и место в очереди;
- **релизы** — ``release_service``: что и когда выкатили;
- **вехи** — ``milestone_service``, с прогнозом по задачам обязательных пунктов;
- **план** — ``forecast_snapshot_service``: прогноз, сохранённый раньше. Сдвиг — на
  сколько дней факт или нынешний прогноз позже плана.

Если задачу закрыли без записанного начала (старше журнала, или ``complete`` сам
сделал checkout), отрезок не выдумывается: ``work`` пуст, есть ``completed_at``.

Модуль только читает (контракт C-11). Прогноз — не срок.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Final, Literal, NotRequired, TypedDict

from sqlalchemy import select

from cod_doc.domain.entities import TaskStatus, canonical_task_status
from cod_doc.infra.models import PlanModel, PlanSectionModel, TaskModel
from cod_doc.services import (
    forecast_snapshot_service,
    metrics_service,
    milestone_service,
    release_service,
    roadmap_service,
)
from cod_doc.services.forecast_snapshot_service import (
    PlannedPayload,  # noqa: TC001 — FastMCP читает TypedDict
)
from cod_doc.services.milestone_service import MilestonePayload
from cod_doc.services.plan_service import PlanNotFoundError
from cod_doc.services.release_service import ReleasePayload  # noqa: TC001 — FastMCP читает TypedDict

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.roadmap import Roadmap

__all__ = [
    "TimelinePayload",
    "TimelinePlanPayload",
    "TimelineTaskPayload",
    "against_plan",
    "build",
    "latest_forecast",
]

_IN_PROGRESS: Final = TaskStatus.IN_PROGRESS_NEW.value
_DONE: Final = TaskStatus.DONE.value
#: Короче — не работа, а checkout, который ``complete`` сделал сам (ADO-038).
_MIN_SPAN: Final = timedelta(minutes=1)
_SECONDS_PER_HOUR: Final = 3600.0

MEANING: Final = (
    "work = time in status in_progress, from the event journal (wall clock, idle time "
    "included); empty work on a done task = the start was not recorded. p50/p85 are a "
    "throughput forecast, not deadlines; planned = an earlier forecast kept to compare with."
)


class WorkSpanPayload(TypedDict):
    start: str
    end: str


class TimelineTaskPayload(TypedDict):
    task_id: str
    title: str
    status: str
    section_letter: str
    work: list[WorkSpanPayload]
    completed_at: str | None
    #: Прогноз: очередь доходит до задачи с ``queue_from``, закрыта к ``p50`` (``p85``).
    queue_from: str | None
    p50: str | None
    p85: str | None
    #: Сохранённый прогноз (``None`` — снимка нет) и сдвиг в днях: больше нуля — позже.
    planned: PlannedPayload | None
    shift_days: int | None


class TimelinePlanPayload(TypedDict):
    scope: str
    principle: str | None
    done: int
    total: int
    work_started: str | None
    last_completed: str | None
    work_hours: float
    p50: str | None
    p85: str | None
    #: По задачам, у которых план есть: заведённые позже сдвиг не меняют.
    planned: PlannedPayload | None
    shift_days: int | None
    tasks: NotRequired[list[TimelineTaskPayload]]


class TimelineMilestonePayload(MilestonePayload):
    #: Прогноз последнего обязательного пункта; ``None`` — достигнута или без даты.
    p50: str | None
    p85: str | None


class TimelinePayload(TypedDict):
    meaning: str
    now: str
    plans: list[TimelinePlanPayload]
    #: Выкаченные версии проекта, от последней к первой; ``plan_scope`` их не сужает.
    releases: list[ReleasePayload]
    #: Вехи проекта, по горизонтам; ``plan_scope`` их не сужает.
    milestones: list[TimelineMilestonePayload]
    warnings: list[str]
    #: Цикл в графе зависимостей: очереди и прогноза нет, есть только факт.
    cycle: str | None


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _spans(
    transitions: Sequence[tuple[str, datetime]],
    *,
    status: str,
    closed: datetime | None,
    now: datetime,
) -> list[tuple[datetime, datetime]]:
    """Отрезки ``in_progress``. Незакрытый тянется до закрытия задачи или до ``now``.

    Задача, ушедшая из работы без события, конца не имеет — такой отрезок
    отбрасывается, а не тянется до сегодня.
    """
    out: list[tuple[datetime, datetime]] = []
    for i, (state, start) in enumerate(transitions):
        if state != _IN_PROGRESS:
            continue
        if i + 1 < len(transitions):
            end = transitions[i + 1][1]
        elif status == _DONE and closed is not None:
            end = closed
        elif status == _IN_PROGRESS:
            end = now
        else:
            continue
        if end - start < _MIN_SPAN:
            continue
        # Повторный checkout того же агента продолжает отрезок, а не рвёт его.
        if out and out[-1][1] == start:
            out[-1] = (out[-1][0], end)
        else:
            out.append((start, end))
    return out


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def build(
    session: Session,
    *,
    project_id: ProjectId,
    now: datetime,
    plan_scope: str | None = None,
    with_tasks: bool = False,
    include_backlog: bool = False,
    roadmap: Roadmap | None = None,
) -> TimelinePayload:
    """Планы проекта на шкале времени: факт работы и прогноз.

    Порядок планов — очередь работ, затем закрытые, от последнего закрытия.
    ``cancelled`` не входят, ``backlog`` — только с ``include_backlog``.
    ``plan_scope`` оставляет один план (неизвестный — ``PlanNotFoundError``);
    прогноз и тогда считается по очереди всего проекта. ``roadmap`` — уже
    построенная карта, чтобы страница не считала прогноз дважды.
    """
    cycle = None
    if roadmap is None:
        try:
            roadmap = roadmap_service.build(
                session, project_id=project_id, asof=now.date(), include_backlog=include_backlog
            )
        except roadmap_service.RoadmapCycleError as exc:
            cycle = str(exc)
    places = roadmap_service.places(roadmap) if roadmap else {}
    hidden = {TaskStatus.CANCELLED.value} | (
        set() if include_backlog else {TaskStatus.BACKLOG.value}
    )

    plans_stmt = select(PlanModel.scope, PlanModel.principle).where(
        PlanModel.project_id == project_id
    )
    tasks_stmt = (
        select(
            TaskModel.task_id,
            TaskModel.title,
            TaskModel.status,
            TaskModel.completed_at,
            PlanModel.scope,
            PlanSectionModel.letter,
        )
        .join(PlanModel, PlanModel.row_id == TaskModel.plan_id)
        .join(PlanSectionModel, PlanSectionModel.row_id == TaskModel.section_id)
        .where(TaskModel.project_id == project_id)
    )
    if plan_scope is not None:
        plans_stmt = plans_stmt.where(PlanModel.scope == plan_scope)
        tasks_stmt = tasks_stmt.where(PlanModel.scope == plan_scope)
    principles = {scope: principle for scope, principle in session.execute(plans_stmt).all()}
    if plan_scope is not None and plan_scope not in principles:
        raise PlanNotFoundError(f"Plan not found: {plan_scope}")

    rows = session.execute(tasks_stmt).all()
    journal = metrics_service.status_transitions(
        session, project_id, task_ids=None if plan_scope is None else [r[0] for r in rows]
    )
    snapshots = forecast_snapshot_service.load(session, project_id)
    grouped: dict[str, list[tuple[tuple[int, float, str], TimelineTaskPayload]]] = {}
    for task_id, title, raw_status, completed_at, scope, letter in rows:
        status = canonical_task_status(raw_status)
        if status in hidden:
            continue
        closed = _utc(completed_at) if status == _DONE and completed_at is not None else None
        spans = _spans(journal.get(task_id, ()), status=status, closed=closed, now=now)
        place = places.get(task_id, roadmap_service.NOWHERE)
        planned = snapshots.planned(task_id, closed=closed)
        first = spans[0][0] if spans else closed
        # Закрытые — по времени работы, за ними открытые в порядке очереди.
        key = (place.position, first.timestamp() if first else 0.0, task_id)
        grouped.setdefault(scope, []).append(
            (
                key,
                {
                    "task_id": task_id,
                    "title": title,
                    "status": status,
                    "section_letter": letter,
                    "work": [{"start": a.isoformat(), "end": b.isoformat()} for a, b in spans],
                    "completed_at": _iso(closed),
                    "queue_from": _iso(place.queue_from),
                    "p50": _iso(place.p50),
                    "p85": _iso(place.p85),
                    "planned": planned,
                    "shift_days": _shift(planned, closed.date() if closed else place.p50),
                },
            )
        )

    order = {bar.scope: i for i, bar in enumerate(roadmap.queue.plans)} if roadmap else {}
    plans = [
        _plan(scope, principles[scope], [task for _key, task in sorted(items, key=lambda x: x[0])])
        for scope, items in grouped.items()
    ]
    plans.sort(key=lambda p: p["last_completed"] or "", reverse=True)
    plans.sort(key=lambda p: order.get(p["scope"], len(order)))
    if not with_tasks:
        for plan in plans:
            del plan["tasks"]
    return {
        "meaning": MEANING,
        "now": now.isoformat(),
        "plans": plans,
        "releases": release_service.list_for_project(session, project_id),
        "milestones": [
            _milestone(row, places)
            for row in milestone_service.list_for_project(session, project_id)
        ],
        "warnings": [str(w) for w in roadmap.forecast.warnings] if roadmap else [],
        "cycle": cycle,
    }


def latest_forecast(
    tasks: Sequence[TimelineTaskPayload], quantile: Literal["p50", "p85"]
) -> str | None:
    """Когда закроется последняя открытая задача; хоть одна без даты — даты нет."""
    dates = [task[quantile] for task in tasks if task["status"] != _DONE]
    return max((d for d in dates if d), default=None) if all(dates) else None


def _shift(planned: PlannedPayload | None, end: date | None) -> int | None:
    if planned is None or end is None:
        return None
    return (end - date.fromisoformat(planned["p50"])).days


def against_plan(
    tasks: Sequence[TimelineTaskPayload],
) -> tuple[PlannedPayload | None, int | None]:
    """План группы задач и его сдвиг; задачи без плана не участвуют."""
    pairs = [(task, task["planned"]) for task in tasks]
    known = [(task, planned) for task, planned in pairs if planned is not None]
    if not known:
        return None, None
    planned: PlannedPayload = {
        "asof": min(p["asof"] for _task, p in known),
        "start": min(p["start"] for _task, p in known),
        "p50": max(p["p50"] for _task, p in known),
    }
    ends = [(t["completed_at"] or t["p50"] or "")[:10] for t, _planned in known]
    return planned, _shift(planned, date.fromisoformat(max(ends)) if all(ends) else None)


def _milestone(
    row: MilestonePayload, places: Mapping[str, roadmap_service.Place]
) -> TimelineMilestonePayload:
    """Веху закроет последняя задача обязательных пунктов.

    Пункт без открытых задач в очереди (историю ещё не разложили, задачи в
    backlog) предсказать нечем: даты нет у всей вехи.
    """
    ahead: list[roadmap_service.Place] = []
    known = True
    for item in row["items"]:
        if not item["required"] or item["done"]:
            continue
        waiting = [places[task_id] for task_id in item["tasks"] if task_id in places]
        known = known and bool(waiting)
        ahead += waiting
    p50 = [place.p50 for place in ahead if place.p50 is not None]
    p85 = [place.p85 for place in ahead if place.p85 is not None]
    dated = known and bool(ahead) and len(p50) == len(ahead)
    return {
        **row,
        "p50": _iso(max(p50)) if dated else None,
        "p85": _iso(max(p85)) if dated and len(p85) == len(ahead) else None,
    }


def _plan(
    scope: str, principle: str | None, tasks: list[TimelineTaskPayload]
) -> TimelinePlanPayload:
    spans = [span for task in tasks for span in task["work"]]
    seconds = sum(
        (datetime.fromisoformat(s["end"]) - datetime.fromisoformat(s["start"])).total_seconds()
        for s in spans
    )
    planned, shift = against_plan(tasks)
    # ISO-строки одного вида (UTC) сравниваются как время.
    return {
        "scope": scope,
        "principle": principle,
        "done": sum(task["status"] == _DONE for task in tasks),
        "total": len(tasks),
        "work_started": min((s["start"] for s in spans), default=None),
        "last_completed": max(
            (t["completed_at"] for t in tasks if t["completed_at"]), default=None
        ),
        "work_hours": round(seconds / _SECONDS_PER_HOUR, 1),
        "p50": latest_forecast(tasks, "p50"),
        "p85": latest_forecast(tasks, "p85"),
        "planned": planned,
        "shift_days": shift,
        "tasks": tasks,
    }
