"""`cod-doc roadmap show|timeline` — очередь работ проекта и прогноз (RFC 36 §3.6, ROAD-006).

Зеркало MCP-тула ``roadmap_get``: та же форма ``--json``
(``services.serializers.roadmap_to_dict``, контракт C-04). Даты — прогноз по
пропускной способности, не сроки (C-19). Порядок меняют
``cod-doc queue move`` и ``cod-doc plan move``.

Импорты ``infra``/``services`` — в теле команды: ``import cod_doc.cli`` не
тянет SQLAlchemy (ADO-179). ``--json`` печатается через ``click.echo``, а не
rich (ADO-176).
"""

from __future__ import annotations

import json as _json
from datetime import date
from typing import TYPE_CHECKING

import click
from rich.console import Console
from rich.table import Table
from rich.text import Text

if TYPE_CHECKING:
    from cod_doc.config import Config
    from cod_doc.services.serializers import RoadmapPayload
    from cod_doc.services.timeline_service import (
        TimelinePayload,
        TimelinePlanPayload,
        TimelineTaskPayload,
    )

console = Console()

_FLAG_MARKS = {
    "in_progress": "▶",
    "blocked": "⛔",
    "pulled": "↑",
    "cross_plan": "⇄",
    "backlog": "·",
}
#: В ``roadmap timeline`` — только последние; все отдаёт ``release list``.
_RELEASES_SHOWN = 5

_WARNINGS = {
    "inflow_exceeds": "за окно создано больше задач, чем закрыто — даты оптимистичны",
    "short_sample": "истории меньше 4 недель — показан только порядок",
    "zero_sample": "за окно не закрыто ни одной задачи — показан только порядок",
    "beyond_horizon": "хвост очереди дальше 26 недель — без дат",
}


@click.group()
def roadmap() -> None:
    """Дорожная карта: порядок работ проекта и прогноз «когда очередь дойдёт»."""


@roadmap.command("show")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--plan", "plan_scope", default=None, help="Только строки этого плана")
@click.option("--include-backlog", is_flag=True, default=False, help="Включить backlog")
@click.option("--weeks", type=int, default=8, show_default=True, help="Окно выборки, недель")
@click.option("--seed", type=int, default=0, show_default=True, help="Seed Монте-Карло")
@click.option(
    "--asof",
    default=None,
    help="Дата отсчёта прогноза YYYY-MM-DD (по умолчанию — сегодня, UTC)",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def roadmap_show(
    ctx: click.Context,
    project: str,
    plan_scope: str | None,
    include_backlog: bool,
    weeks: int,
    seed: int,
    asof: str | None,
    as_json: bool,
) -> None:
    """Очередь задач всего проекта с прогнозом p50/p85.

    Порядок: место в очереди работ (cod-doc queue move) → секция → приоритет → task_id;
    блокер подтягивается к задаче, которую держит, даже из другого плана.
    Даты — когда очередь примерно дойдёт до задачи по закрытым за неделю,
    не сроки.
    """
    from datetime import UTC, datetime

    from cod_doc.cli._common import require_project_id_click
    from cod_doc.infra.db import db_for_entry, transactional
    from cod_doc.services import roadmap_service
    from cod_doc.services.serializers import roadmap_to_dict

    cfg: Config = ctx.obj["config"]
    entry = cfg.get_project(project)
    if entry is None:
        raise click.ClickException(f"Project not found: {project}")
    try:
        day = date.fromisoformat(asof) if asof else datetime.now(UTC).date()
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--asof") from None

    factory, engine = db_for_entry(entry)
    try:
        with transactional(factory) as session:
            project_id = require_project_id_click(session, project)
            try:
                built = roadmap_service.build(
                    session,
                    project_id=project_id,
                    asof=day,
                    include_backlog=include_backlog,
                    weeks=weeks,
                    seed=seed,
                )
            except roadmap_service.RoadmapCycleError as exc:
                raise click.ClickException(str(exc)) from None
    finally:
        engine.dispose()
    payload = roadmap_to_dict(built, plan_scope=plan_scope)

    if as_json:
        click.echo(_json.dumps(payload, ensure_ascii=False))
        return
    _print(payload)


def _print(payload: RoadmapPayload) -> None:
    forecast = payload["forecast"]
    console.print(
        f"Дорожная карта на {forecast['asof']} — даты ≈ прогноз по пропускной "
        f"способности за {len(forecast['sample'])} нед., не сроки",
        style="bold",
        markup=False,
    )
    plans = Table(show_header=True, header_style="bold")
    for col in ("План", "Позиции", "Открыто", "p50 старт", "p50 финиш", "p85 финиш"):
        plans.add_column(col)
    dates = {p["scope"]: p for p in forecast["plans"]}
    for bar in payload["queue"]["plans"]:
        when = dates.get(bar["scope"])
        # Данные проекта — в Text, а не строкой: ячейка Table читает строку
        # как rich-разметку, и заголовок с «[…]» ломал бы вывод.
        plans.add_row(
            Text(bar["scope"]),
            f"{bar['first_position']}–{bar['last_position']}",
            str(bar["open_count"]),
            (when and when["p50_start"]) or "—",
            (when and when["p50_finish"]) or "—",
            (when and when["p85_finish"]) or "—",
        )
    console.print(plans)

    rows = Table(show_header=True, header_style="bold")
    for col in ("#", "Задача", "План", "Секция", "Статус", "p50", "p85", ""):
        rows.add_column(col)
    for row in payload["queue"]["rows"]:
        marks = "".join(_FLAG_MARKS[f] for f in row["flags"])
        if row["pulled_by"]:
            marks += f" ради {', '.join(row['pulled_by'])}"
        rows.add_row(
            str(row["position"]),
            Text(f"{row['task_id']} {row['title']}"),
            Text(row["plan_scope"]),
            row["section_letter"],
            row["status"],
            row["p50"] or "—",
            row["p85"] or "—",
            Text(marks),
        )
    console.print(rows)
    for warning in forecast["warnings"]:
        console.print(f"⚠ {_WARNINGS.get(warning, warning)}", style="yellow", markup=False)


@roadmap.command("timeline")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--plan", "plan_scope", default=None, help="Один план, с его задачами")
@click.option("--include-backlog", is_flag=True, default=False, help="Включить backlog")
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def roadmap_timeline(
    ctx: click.Context,
    project: str,
    plan_scope: str | None,
    include_backlog: bool,
    as_json: bool,
) -> None:
    """Когда над планами работали и когда до них дойдёт очередь.

    Факт — время в статусе «в работе» по журналу событий, вместе с простоем.
    Даты вперёд — прогноз, не сроки. Зеркало MCP-тула timeline_get.
    """
    from datetime import UTC, datetime

    from cod_doc.cli._common import require_project_id_click
    from cod_doc.infra.db import db_for_entry, transactional
    from cod_doc.services import timeline_service
    from cod_doc.services.plan_service import PlanNotFoundError

    cfg: Config = ctx.obj["config"]
    entry = cfg.get_project(project)
    if entry is None:
        raise click.ClickException(f"Project not found: {project}")
    factory, engine = db_for_entry(entry)
    try:
        with transactional(factory) as session:
            payload = timeline_service.build(
                session,
                project_id=require_project_id_click(session, project),
                now=datetime.now(UTC),
                plan_scope=plan_scope,
                with_tasks=plan_scope is not None,
                include_backlog=include_backlog,
            )
    except PlanNotFoundError as exc:
        raise click.ClickException(str(exc)) from None
    finally:
        engine.dispose()
    if as_json:
        click.echo(_json.dumps(payload, ensure_ascii=False))
        return
    _print_timeline(payload)


def _day(value: str | None) -> str:
    return value[: len("YYYY-MM-DD")] if value else "—"


def _plan_cells(row: TimelinePlanPayload | TimelineTaskPayload) -> tuple[str, str]:
    """План из снимка прогноза и сдвиг от него в днях."""
    planned, shift = row["planned"], row["shift_days"]
    return _day(planned["p50"] if planned else None), "—" if shift is None else f"{shift:+d}"


def _print_timeline(payload: TimelinePayload) -> None:
    if payload["cycle"]:
        console.print(f"⚠ Прогноза нет: {payload['cycle']}", style="yellow", markup=False)
    plans = Table(show_header=True, header_style="bold")
    for col in (
        "План",
        "Закрыто",
        "Начало",
        "Последнее закрытие",
        "В работе, ч",
        "≈ p50",
        "≈ p85",
        "План",
        "Сдвиг",
    ):
        plans.add_column(col)
    for plan in payload["plans"]:
        plans.add_row(
            Text(plan["scope"]),
            f"{plan['done']} из {plan['total']}",
            _day(plan["work_started"]),
            _day(plan["last_completed"]),
            f"{plan['work_hours']:g}",
            _day(plan["p50"]),
            _day(plan["p85"]),
            *_plan_cells(plan),
        )
    console.print(plans)
    if latest := payload["releases"][:_RELEASES_SHOWN]:
        shown = ", ".join(f"{r['version']} {_day(r['released_at'])}" for r in latest)
        console.print(f"Релизы: {shown} (все — cod-doc release list)", markup=False)
    for plan in payload["plans"]:
        if "tasks" not in plan:
            continue
        tasks = Table(show_header=True, header_style="bold")
        for col in ("Задача", "Статус", "Начало", "Закрыта", "≈ p50", "≈ p85", "План", "Сдвиг"):
            tasks.add_column(col)
        for task in plan["tasks"]:
            tasks.add_row(
                Text(f"{task['task_id']} {task['title']}"),
                task["status"],
                _day(task["work"][0]["start"] if task["work"] else None),
                _day(task["completed_at"]),
                _day(task["p50"]),
                _day(task["p85"]),
                *_plan_cells(task),
            )
        console.print(tasks)
