"""Событие начала работы над задачей — по образцу ``doc_events`` (SVC-007).

``checkout_service`` и ``task_service`` историй не знают: ``story_service`` уже
зависит от них, и прямой вызов замкнул бы кольцо импортов. Шина — из ``doc_events``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


@dataclass(frozen=True, slots=True)
class TaskCheckedOut:
    """Задача перешла ``todo → in_progress`` через checkout; ``author`` — взявший её."""

    session: Session
    project_id: ProjectId
    task_id: str
    author: str
