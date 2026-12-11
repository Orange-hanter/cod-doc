"""Coverage DTO + error types for story-service."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum


class StoryNotFoundError(LookupError):
    pass


class StoryAlreadyExistsError(ValueError):
    pass


class AcceptanceNotFoundError(LookupError):
    pass


class SectionNotFoundError(LookupError):
    """Секция с таким ключом не заведена в этом проекте."""


class SectionAlreadyExistsError(ValueError):
    """Ключ секции занят — он уникален в пределах проекта."""


class StoryPersonasError(ValueError):
    """Набор ролей истории отвергнут: неизвестное имя или нарушен инвариант (RFC 42 §3.2)."""


class BrokenLinkError(ValueError):
    """Raised when `link()` target doesn't resolve in the current project."""


class CoverageStatus(StrEnum):
    """Derived coverage state. See [user-stories-graph.md §4]."""

    DRAFT = "draft"
    ACCEPTED = "accepted"
    IN_PROGRESS = "in-progress"
    DELIVERED = "delivered"
    DEFERRED = "deferred"


@dataclass(slots=True)
class StoryCoverage:
    story_id: str
    status: CoverageStatus
    tasks_total: int
    tasks_done: int
    tasks_in_progress: int
    #: ADO-078: отменённые реализующие задачи не держат стори открытой, но и
    #: не притворяются сделанными — число видно отдельно.
    tasks_cancelled: int
    #: DEBT-022: только действующие критерии; снятые (``superseded_by``)
    #: считаются отдельно и в знаменатель не входят.
    acceptance_total: int
    acceptance_met: int
    acceptance_superseded: int = 0
