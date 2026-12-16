"""Типы дорожной карты: очередь работ и прогноз во времени (RFC 36 §3.2.5).

Ничего из этого не хранится: значения собирает ``services/roadmap_service``
на запрос, сериализует ``services/serializers.roadmap_to_dict``, а MCP, CLI
``--json``, REST и веб отдают одну и ту же форму (контракт C-04).

Дата здесь — прогноз «когда очередь примерно дойдёт до задачи» по
пропускной способности проекта, а не срок: ни одно поле не обязательство
(RFC 36 §3.1). Модуль импортирует только stdlib и ``domain`` (контракт C-16).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from datetime import date

    from cod_doc.domain.entities import Priority, TaskStatus

#: Окно выборки пропускной способности, полных недель (контракт C-18).
FORECAST_WINDOW_WEEKS: Final = 8
#: Короче — дат нет, только порядок (C-08).
MIN_SAMPLE_WEEKS: Final = 4
#: Дальше — «за горизонтом», без дат (C-10).
HORIZON_WEEKS: Final = 26
#: Прогонов Монте-Карло.
FORECAST_RUNS: Final = 1000
#: V2 (ROAD-010): окно эмпирики — медиана in_progress_hours по типу за столько дней.
EMPIRICAL_WINDOW_DAYS: Final = 60
#: ROAD-013: факт in_progress_hours короче минуты — переход статуса скриптом, не работа.
MIN_EMPIRICAL_HOURS: Final = 1 / 60


class QueueUnit(StrEnum):
    """В чём меряется очередь и ёмкость недели (RFC 36 §4 V2)."""

    TASKS = "tasks"  # V1: задача — слот, ёмкость — закрытые задачи
    PERSON_HOURS = "person_hours"  # V2: задача — чел·ч, ёмкость — закрытые чел·ч


class DurationSource(StrEnum):
    """Откуда вес задачи в очереди (RFC 36 §4 V2, ROAD-010)."""

    EXPLICIT = "explicit"  # task.estimate_person_hours
    EMPIRICAL = "empirical"  # медиана in_progress_hours закрытых задач того же типа
    UNIFORM = "uniform"  # средняя по проекту — или слот, если очередь в задачах


class QueueFlag(StrEnum):
    """Почему строка очереди требует внимания."""

    IN_PROGRESS = "in_progress"  # в работе (или на ревью) — идёт первой
    BLOCKED = "blocked"  # status blocked, blocked_reason или блокер вне очереди
    PULLED = "pulled"  # подтянута ради задачи, стоящей раньше в порядке
    CROSS_PLAN = "cross_plan"  # есть открытое ребро в другой план
    BACKLOG = "backlog"  # только при include_backlog: ниже точки обязательства


class ForecastWarning(StrEnum):
    """Оговорки прогноза: их показывают рядом с датами, а не в документации."""

    INFLOW_EXCEEDS = "inflow_exceeds"  # за окно создано больше, чем закрыто
    SHORT_SAMPLE = "short_sample"  # недель в выборке меньше MIN_SAMPLE_WEEKS
    ZERO_SAMPLE = "zero_sample"  # ни одной закрытой задачи за окно
    BEYOND_HORIZON = "beyond_horizon"  # хвост очереди дальше HORIZON_WEEKS


class QueueItemKind(StrEnum):
    """Что стоит в единой очереди работ (COR-033)."""

    STORY = "story"
    PLAN = "plan"  # план RFC: любой, кроме потокового `stream`
    TASK = "task"  # задача поддержки: в потоковом плане и без истории


@dataclass(frozen=True, slots=True)
class QueueItem:
    """Место в очереди работ: история, план RFC или задача поддержки."""

    position: int  # с 1
    kind: QueueItemKind
    ref: str
    title: str
    status: str
    #: Ключ продуктового модуля; у плана его нет.
    module: str | None
    #: У плана своего приоритета нет.
    priority: Priority | None
    open_tasks: int
    total_tasks: int
    #: Открытые задачи есть, но взять или продолжить нельзя ни одну.
    blocked: bool


@dataclass(frozen=True, slots=True)
class TransferHint:
    """Подсказка: история ``waiting`` стоит раньше ``owner``, но ждёт её задачу ``task``."""

    task: str
    owner: str
    waiting: str
    text: str


@dataclass(frozen=True, slots=True)
class QueueRow:
    task_id: str
    title: str
    plan_scope: str
    section_letter: str
    position: int
    status: TaskStatus
    priority: Priority
    #: Задача, ради которой эта подтянута вперёд (пусто — стоит на своём месте).
    pulled_by: tuple[str, ...]
    flags: frozenset[QueueFlag]
    #: V2: вес задачи в единицах очереди (чел·ч или 1 — слот) и его источник.
    weight: float = 1.0
    duration_source: DurationSource = DurationSource.UNIFORM
    #: Чьё место в очереди работ несёт задачу (COR-033).
    queue_item: tuple[QueueItemKind, str] | None = None


@dataclass(frozen=True, slots=True)
class PlanBar:
    scope: str
    principle: str | None
    rank: str | None
    first_position: int
    last_position: int
    open_count: int


@dataclass(frozen=True, slots=True)
class Queue:
    rows: tuple[QueueRow, ...]
    plans: tuple[PlanBar, ...]
    unit: QueueUnit = QueueUnit.TASKS


@dataclass(frozen=True, slots=True)
class ThroughputWeek:
    week_start: date
    closed: int
    created: int
    #: V2: закрыто за неделю в чел·ч — весами очереди (оценка/эмпирика), не фактом (ROAD-012).
    closed_weight: float = 0.0


@dataclass(frozen=True, slots=True)
class ForecastRow:
    task_id: str
    p50: date | None
    p85: date | None


@dataclass(frozen=True, slots=True)
class PlanForecast:
    scope: str
    p50_start: date | None
    p50_finish: date | None
    p85_finish: date | None


@dataclass(frozen=True, slots=True)
class Forecast:
    asof: date
    sample: tuple[ThroughputWeek, ...]
    rows: tuple[ForecastRow, ...]
    plans: tuple[PlanForecast, ...]
    warnings: tuple[ForecastWarning, ...]
    runs: int
    seed: int
    unit: QueueUnit = QueueUnit.TASKS


@dataclass(frozen=True, slots=True)
class HistoryBar:
    """Факт (ADO-137): задача от ``created`` до ``completed_at``; в работе — до ``asof``."""

    task_id: str
    title: str
    plan_scope: str
    section_letter: str
    status: TaskStatus
    start: date
    end: date


@dataclass(frozen=True, slots=True)
class Roadmap:
    """Ответ ``roadmap_get``: очередь и прогноз по ней."""

    queue: Queue
    forecast: Forecast
