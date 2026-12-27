"""Событие «порядок работ переставлен» — по образцу ``doc_events`` (SVC-007).

``queue_service`` и ``plan_service`` прогноза не знают: ``roadmap_service`` уже
зависит от них, и прямой вызов замкнул бы кольцо импортов. Шина — из ``doc_events``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


@dataclass(frozen=True, slots=True)
class QueueReordered:
    """Место в очереди работ сменилось; новый порядок уже записан (flush)."""

    session: Session
    project_id: ProjectId
