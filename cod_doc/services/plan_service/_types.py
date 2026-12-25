"""DTO + enum + error types for plan-service results."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import NotRequired, TypedDict

# Рантайм-импорт: FastMCP разворачивает эти TypedDict в схему ответа.
from cod_doc.domain.entities import Priority, Task, TaskStatus, TaskType  # noqa: TC001


class SectionProgressPayload(TypedDict):
    letter: str
    title: str
    total: int
    done: int
    cancelled: int
    remaining: int
    status: DerivedStatus


class PlanProgressPayload(TypedDict):
    scope: str
    total: int
    done: int
    in_progress: int
    cancelled: int
    remaining: int
    status: DerivedStatus
    sections: NotRequired[list[SectionProgressPayload]]


class PlanSummaryPayload(TypedDict):
    scope: str
    principle: str | None
    status: DerivedStatus
    total: int
    done: int
    in_progress: int
    cancelled: int
    remaining: int


class ChainEntryPayload(TypedDict):
    task_id: str
    title: str
    status: TaskStatus
    depth: int


class PlanAuditPayload(TypedDict):
    issues_total: int
    cycles: list[list[str]]
    done_with_unfinished_blocks: list[str]
    critical_path_length: int


class TaskNode(TypedDict):
    """Узел ``chain_layout``; status/priority/type — str у чужого значения колонки."""

    row_id: int
    task_id: str
    title: str
    status: TaskStatus | str
    priority: Priority | str
    type: TaskType | str
    section_id: int
    has_acceptance: bool
    blocked_reason: str


class ChainNode(TaskNode):
    is_critical: bool
    is_ready: bool
    prereq_ids: list[str]
    dep_ids: list[str]


class ChainLevel(TypedDict):
    level: int
    tasks: list[ChainNode]


class ChainLayout(TypedDict):
    levels: list[ChainLevel]
    critical_path: list[str]
    ready_ids: set[str]
    edge_count: int
    task_count: int
    max_level: int


class PlanNotFoundError(LookupError):
    pass


class TaskNotFoundInPlanError(LookupError):
    pass


class UnknownModuleError(ValueError):
    """Продуктового модуля (``story_section``) с таким ключом в проекте нет."""

    def __init__(self, key: str) -> None:
        super().__init__(f"module {key!r} not found in project; see story_section_list")
        self.key = key


class ModuleHasTasksError(ValueError):
    """Модуль, в чьей секции потокового плана есть задачи, не удаляется."""

    def __init__(self, key: str, task_count: int) -> None:
        super().__init__(
            f"module {key!r} still holds {task_count} task(s) in plan 'stream': "
            "merge it or move them first"
        )
        self.key = key
        self.task_count = task_count


class DerivedStatus(StrEnum):
    EMPTY = "empty"
    PENDING = "pending"
    IN_PROGRESS = "in-progress"
    DONE = "done"


#: Проценты рисуются целыми — как до ADO-078.
_PERCENT = 100


def _pct_closed(total: int, done: int, cancelled: int) -> int:
    """Доля закрытого в процентах: ``done`` и ``cancelled`` вместе (ADO-078).

    Страницы считали ``done / total``, и план, закрытый целиком со статусом
    DONE, рисовал «80%», если две задачи из десяти отменены. Статус и процент
    должны отвечать на один вопрос — «сколько закрыто», — а разбивку «сделано /
    отменено» несут отдельные счётчики. Формула одна на весь слой, а не по копии
    на каждый шаблон.

    Округление — вниз, а не ``round``: иначе 199 закрытых из 200 давали бы
    «100%» при статусе не DONE — то же расхождение статуса и процента, только
    в обратную сторону (ai-review #87). Вниз — значит 100 ровно тогда, когда
    закрыто всё.
    """
    if total <= 0:
        return 0
    return (done + cancelled) * _PERCENT // total


@dataclass(frozen=True, slots=True)
class ReadyBatch:
    """Ready-выборка с числом отфильтрованных «чужих» задач (RFC 27 F13).

    ``skipped_foreign`` — сколько задач отброшено фильтром ``local_only``
    (все ``affects_files`` — абсолютные пути вне ``root_path`` проекта).
    """

    tasks: list[Task]
    skipped_foreign: int


@dataclass(slots=True)
class SectionProgress:
    section_id: int
    letter: str
    title: str
    slug: str
    position: int
    total: int
    done: int
    in_progress: int
    cancelled: int
    status: DerivedStatus

    @property
    def remaining(self) -> int:
        """Сколько задач ещё требуют работы. См. :class:`PlanProgress`."""
        return max(0, self.total - self.done - self.cancelled)

    @property
    def pct_closed(self) -> int:
        """Процент закрытого для прогресс-бара — см. :func:`_pct_closed`."""
        return _pct_closed(self.total, self.done, self.cancelled)


@dataclass(slots=True)
class PlanProgress:
    plan_id: int
    scope: str
    total: int
    done: int
    in_progress: int
    cancelled: int
    status: DerivedStatus
    sections: list[SectionProgress] = field(default_factory=list)

    def to_payload(self, *, with_sections: bool) -> PlanProgressPayload:
        """Строка плана: одна форма у MCP ``plan_progress`` и CLI."""
        out: PlanProgressPayload = {
            "scope": self.scope,
            "total": self.total,
            "done": self.done,
            "in_progress": self.in_progress,
            "cancelled": self.cancelled,
            "remaining": self.remaining,
            "status": self.status,
        }
        if with_sections:
            out["sections"] = [
                {
                    "letter": s.letter,
                    "title": s.title,
                    "total": s.total,
                    "done": s.done,
                    "cancelled": s.cancelled,
                    "remaining": s.remaining,
                    "status": s.status,
                }
                for s in self.sections
            ]
        return out

    @property
    def remaining(self) -> int:
        """Сколько задач ещё требуют работы (ADO-078).

        Остаток — это `total` минус ОБА закрытых состояния, а не только
        ``done``: ``task_status_machine.TERMINAL_STATUSES`` = ``{done,
        cancelled}``, и отменённая задача работы не требует. До правки
        `remaining = total - done` держал отменённые в остатке вечно — на
        живом плане `adoption-2026-08` четыре таких задачи числились
        несделанными третий месяц.

        `cancelled` при этом НЕ прибавляется к `done`: число отменённых
        видно отдельным полем, а не растворяется в «сделано» (acceptance
        ADO-078 §2). «Сделано 8, отменено 2, осталось 0» и «сделано 10» —
        разные факты о плане.

        `backlog` в остатке ОСТАЁТСЯ: это припаркованная работа, а не
        закрытая. Переход `backlog → todo` разрешён
        (``ALLOWED_TRANSITIONS``), и решение «не делать» выражается
        переводом в `cancelled`. Считать его закрытым значило бы завести
        третье определение «закрыто» рядом с ``TERMINAL_STATUSES`` и
        литералами вьюх — ровно ту рассинхронизацию, которую убирали 0038 и
        ADO-078.

        ``max(0, …)``: счётчики приходят из вьюх одной выборкой и в норме
        сходятся, но отрицательный остаток на странице хуже нуля.
        """
        return max(0, self.total - self.done - self.cancelled)

    @property
    def pct_closed(self) -> int:
        """Процент закрытого для прогресс-бара — см. :func:`_pct_closed`."""
        return _pct_closed(self.total, self.done, self.cancelled)


@dataclass(slots=True)
class PlanAuditReport:
    plan_id: int
    cycles: list[list[str]]
    done_with_unfinished_blocks: list[str]
    critical_path_length: int = 0  # populated by audit() via critical_path()

    @property
    def issues_total(self) -> int:
        return len(self.cycles) + len(self.done_with_unfinished_blocks)

    def to_payload(self) -> PlanAuditPayload:
        return {
            "issues_total": self.issues_total,
            "cycles": self.cycles,
            "done_with_unfinished_blocks": self.done_with_unfinished_blocks,
            "critical_path_length": self.critical_path_length,
        }


@dataclass(slots=True)
class ChainEntry:
    """One task in a forward/reverse chain or critical path."""

    task_id: str
    title: str
    status: TaskStatus
    depth: int  # 0 = directly adjacent, increasing away from start

    def to_payload(self) -> ChainEntryPayload:
        return {
            "task_id": self.task_id,
            "title": self.title,
            "status": self.status,
            "depth": self.depth,
        }


@dataclass(slots=True)
class CriticalPathResult:
    """Longest sequential chain of blocks-edges in a plan."""

    plan_id: int
    task_ids: list[str]  # ordered from source to sink
    chain: list[ChainEntry]  # same order, with metadata
    length: int  # number of tasks (0 = empty plan)
