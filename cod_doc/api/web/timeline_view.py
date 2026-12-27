"""Данные таймлайна для ``static/cod_doc_timeline.js`` (COR-055, RFC 36 §3.5).

Сервер отдаёт время, раскладывает его браузер: шкала тянется и масштабируется,
поэтому координат здесь нет. Один вид на двух экранах:

- :func:`plan_groups` — ``/p/{slug}/roadmap``: строка на план в порядке очереди;
- :func:`section_groups` — страница плана (ADO-137): строка на секцию.

Те же строки фрагмент печатает таблицей — для чтения без JS и с клавиатуры.
Ключи задач короткие: на Orakul их больше тысячи в одной странице.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, TypedDict

from cod_doc.api.web.relations import safe_url
from cod_doc.services.timeline_service import against_plan, latest_forecast

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from cod_doc.services.timeline_service import TimelinePayload, TimelineTaskPayload


class TaskView(TypedDict):
    id: str
    t: str  # заголовок
    s: str  # статус
    w: list[list[int]]  # отрезки работы, секунды эпохи
    e: int | None  # закрыта
    p: list[int | None] | None  # прогноз: очередь дошла, p50, p85 (None — за горизонтом)
    b: list[int] | None  # план из снимка прогноза: начало, p50


class GroupView(TypedDict):
    key: str
    label: str
    hint: str
    href: str | None
    #: Есть открытые задачи: закрытые группы экран прячет за тумблером.
    open: bool
    done: int
    total: int
    hours: float
    started: str | None
    closed: str | None
    p50: str | None
    #: План из снимка прогноза и сдвиг от него в днях.
    planned: str | None
    shift: int | None
    tasks: list[TaskView]


class ReleaseView(TypedDict):
    v: str  # версия
    at: int
    day: str
    t: str | None  # одной строкой, что внутри
    u: str | None  # описание релиза
    n: list[str]  # состав: id историй и задач


class MilestoneView(TypedDict):
    k: str
    t: str  # название
    h: str  # горизонт словами
    d: int  # обязательных пунктов сделано
    n: int  # и всего
    ok: bool  # достигнута
    at: int | None  # когда достигнута или прогноз p50; None — на шкале её нет
    hi: int | None  # прогноз p85
    day: str | None  # та же дата словами: ``≈`` — прогноз
    ids: list[str]  # задачи вехи


class TimelineView(TypedDict):
    now: int
    task_base: str
    groups: list[GroupView]
    #: По возрастанию даты — в порядке шкалы.
    releases: list[ReleaseView]
    milestones: list[MilestoneView]
    #: Есть хоть один план из снимка: без него экран о плане молчит.
    planned: bool


_SECONDS_PER_HOUR = 3600

HORIZON_LABELS = {"now": "сейчас", "next": "дальше", "later": "потом"}


def _epoch(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp())


def _day_start(value: str) -> int:
    return int(datetime.combine(date.fromisoformat(value), time.min, tzinfo=UTC).timestamp())


def _day_end(value: str) -> int:
    """Дата прогноза — «к концу этого дня»."""
    return _day_start(value) + int(timedelta(days=1).total_seconds())


def _task(task: TimelineTaskPayload, now: int) -> TaskView:
    begins, p50, p85 = task["queue_from"], task["p50"], task["p85"]
    planned = task["planned"]
    forecast: list[int | None] | None = None
    if begins is not None and p50 is not None:
        end = _day_end(p50)
        forecast = [min(max(now, _day_start(begins)), end), end, _day_end(p85) if p85 else None]
    return {
        "id": task["task_id"],
        "t": task["title"],
        "s": task["status"],
        "w": [[_epoch(span["start"]), _epoch(span["end"])] for span in task["work"]],
        "e": _epoch(task["completed_at"]) if task["completed_at"] else None,
        "p": forecast,
        "b": [_day_start(planned["start"]), _day_end(planned["p50"])] if planned else None,
    }


def _date(epoch: int | None) -> str | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, UTC).date().isoformat()


def _group(
    key: str,
    label: str,
    tasks: Sequence[TimelineTaskPayload],
    *,
    now: int,
    hint: str = "",
    href: str | None = None,
) -> GroupView:
    views = [_task(task, now) for task in tasks]
    spans = [span for view in views for span in view["w"]]
    done = sum(task["status"] == "done" for task in tasks)
    planned, shift = against_plan(tasks)
    return {
        "key": key,
        "label": label,
        "hint": hint,
        "href": href,
        "open": done < len(views),
        "done": done,
        "total": len(views),
        "hours": round(sum(end - start for start, end in spans) / _SECONDS_PER_HOUR, 1),
        "started": _date(min((start for start, _end in spans), default=None)),
        "closed": _date(max((v["e"] for v in views if v["e"] is not None), default=None)),
        "p50": latest_forecast(tasks, "p50"),
        "planned": planned["p50"] if planned else None,
        "shift": shift,
        "tasks": views,
    }


def _has_plan(timeline: TimelinePayload) -> bool:
    return any(task["planned"] for plan in timeline["plans"] for task in plan.get("tasks", []))


def _milestones(timeline: TimelinePayload) -> list[MilestoneView]:
    out: list[MilestoneView] = []
    for row in timeline["milestones"]:
        at, p50, p85 = row["reached_at"], row["p50"], row["p85"]
        moment = _epoch(at) if at else _day_end(p50) if p50 else None
        out.append(
            {
                "k": row["key"],
                "t": row["title"],
                "h": HORIZON_LABELS.get(str(row["horizon"]), str(row["horizon"])),
                "d": row["done"],
                "n": row["total"],
                "ok": row["reached"],
                "at": moment,
                "hi": _day_end(p85) if p85 else None,
                "day": at[:10] if at else f"≈ {p50}" if p50 else None,
                "ids": sorted({task for item in row["items"] for task in item["tasks"]}),
            }
        )
    return out


def _releases(timeline: TimelinePayload) -> list[ReleaseView]:
    return [
        {
            "v": release["version"],
            "at": _epoch(release["released_at"]),
            "day": release["released_at"][:10],
            "t": release["summary"],
            "u": safe_url(release["url"]),
            "n": [ref.partition(":")[2] for ref in release["ships"]],
        }
        for release in reversed(timeline["releases"])
    ]


def plan_groups(
    timeline: TimelinePayload, *, slug: str, plan_href: Callable[[str], str | None]
) -> TimelineView:
    now = _epoch(timeline["now"])
    return {
        "now": now,
        "task_base": f"/p/{slug}/tasks/",
        "groups": [
            _group(
                plan["scope"],
                plan["scope"],
                plan.get("tasks", []),
                now=now,
                hint=plan["principle"] or "",
                href=plan_href(plan["scope"]),
            )
            for plan in timeline["plans"]
        ],
        "releases": _releases(timeline),
        "milestones": _milestones(timeline),
        "planned": _has_plan(timeline),
    }


def section_groups(
    timeline: TimelinePayload, *, slug: str, sections: Sequence[tuple[str, str]]
) -> TimelineView:
    """``timeline`` — ответ с одним планом; секции без задач на шкале не нужны."""
    now = _epoch(timeline["now"])
    tasks = [task for plan in timeline["plans"] for task in plan.get("tasks", [])]
    groups = [
        _group(letter, f"{letter} · {title}", mine, now=now)
        for letter, title in sections
        if (mine := [task for task in tasks if task["section_letter"] == letter])
    ]
    return {
        "now": now,
        "task_base": f"/p/{slug}/tasks/",
        "groups": groups,
        "releases": _releases(timeline),
        "milestones": _milestones(timeline),
        "planned": _has_plan(timeline),
    }
