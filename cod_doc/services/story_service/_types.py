"""Coverage DTO + error types for story-service."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from cod_doc.domain.entities import StorySection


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


class SectionHasStoriesError(ValueError):
    """Непустую секцию удалять нельзя — сначала разнести истории или слить её."""

    def __init__(self, key: str, story_count: int) -> None:
        super().__init__(
            f"section {key!r} still holds {story_count} stories: merge it or reassign them first"
        )
        self.key = key
        self.story_count = story_count


@dataclass(slots=True)
class SectionMerge:
    """Итог слияния. ``source`` — снимок удалённой секции: её границы никуда не перенесены."""

    target: StorySection
    source: StorySection
    moved_story_ids: list[str]


class StoryPersonasError(ValueError):
    """Набор ролей истории отвергнут: неизвестное имя или нарушен инвариант (RFC 42 §3.2)."""


class BrokenLinkError(ValueError):
    """Raised when `link()` target doesn't resolve in the current project."""


class CoverageStatus(StrEnum):
    """Derived coverage state. See [user-stories-graph.md §4]."""

    DRAFT = "draft"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    READY_FOR_REVIEW = "ready_for_review"  # единственное, чего нет среди состояний истории
    IN_REVIEW = "in_review"
    ACCEPTED = "accepted"
    DELIVERED = "delivered"
    DEFERRED = "deferred"


class StoryCoveragePayload(TypedDict):
    story_id: str
    status: CoverageStatus
    tasks_total: int
    tasks_done: int
    tasks_in_progress: int
    tasks_cancelled: int
    acceptance_total: int
    acceptance_met: int
    acceptance_superseded: int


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

    def to_payload(self) -> StoryCoveragePayload:
        """Одна форма на MCP и CLI."""
        return {
            "story_id": self.story_id,
            "status": self.status,
            "tasks_total": self.tasks_total,
            "tasks_done": self.tasks_done,
            "tasks_in_progress": self.tasks_in_progress,
            "tasks_cancelled": self.tasks_cancelled,
            "acceptance_total": self.acceptance_total,
            "acceptance_met": self.acceptance_met,
            "acceptance_superseded": self.acceptance_superseded,
        }
