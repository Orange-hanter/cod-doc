"""Снимки прогноза: план, с которым таймлайн сравнивает факт (RFC 36 §3.2.6, COR-056).

Сам прогноз ничего не пишет (C-11). Снимок сохраняют двое: рутина
``forecast_snapshot`` и перестановка очереди (``queue_events.QueueReordered``).
На день один снимок; снятый перестановкой заменяет прежний за этот день, рутина
готовый не трогает.

План задачи — первый снимок с её датой после последней перестановки очереди.
Переставили очередь — план начинается заново; задача, заведённая позже, получает
план со следующим снимком. У закрытой задачи считаются снимки до закрытия.

Снимок — не срок: он ничего не обещает и на очередь не влияет.

Caller owns the transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, TypedDict

from sqlalchemy import select

from cod_doc.infra.models import ForecastSnapshotModel
from cod_doc.services import roadmap_service
from cod_doc.services.doc_events import subscribe
from cod_doc.services.queue_events import QueueReordered

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

__all__ = ["PlannedPayload", "Snapshots", "load", "register", "take"]

#: Сколько последних снимков читает таймлайн: у более старой работы плана нет.
_READ_LAST: Final = 180


class PlannedPayload(TypedDict):
    asof: str  # день снимка
    start: str
    p50: str


@dataclass(frozen=True, slots=True)
class Snapshots:
    """Снимки проекта, от старых к новым."""

    rows: Sequence[ForecastSnapshotModel]

    def planned(self, task_id: str, *, closed: datetime | None) -> PlannedPayload | None:
        """План задачи; ``closed`` — когда закрыта, ``None`` — открыта."""
        plan: PlannedPayload | None = None
        for row in self.rows:
            taken = row.taken_at if row.taken_at.tzinfo else row.taken_at.replace(tzinfo=UTC)
            if closed is not None and taken > closed:
                break
            if row.replan:
                plan = None
            if plan is None and (dates := row.payload_json.get(task_id)):
                plan = {"asof": row.asof.isoformat(), "start": dates[0], "p50": dates[1]}
        return plan


def load(session: Session, project_id: ProjectId) -> Snapshots:
    latest = session.scalars(
        select(ForecastSnapshotModel)
        .where(ForecastSnapshotModel.project_id == project_id)
        .order_by(ForecastSnapshotModel.asof.desc())
        .limit(_READ_LAST)
    ).all()
    return Snapshots(latest[::-1])


def take(session: Session, project_id: ProjectId, *, now: datetime, replan: bool = False) -> bool:
    """Сохранить прогноз на сегодня; ``False`` — снимать нечего или день уже снят.

    Нечего — цикл в графе зависимостей или ни одной задачи с датой.
    """
    asof = now.astimezone(UTC).date()
    row = session.scalars(
        select(ForecastSnapshotModel).where(
            ForecastSnapshotModel.project_id == project_id, ForecastSnapshotModel.asof == asof
        )
    ).first()
    if row is not None and not replan:
        return False
    try:
        roadmap = roadmap_service.build(session, project_id=project_id, asof=asof)
    except roadmap_service.RoadmapCycleError:
        return False
    dates = {
        task_id: [place.queue_from.isoformat(), place.p50.isoformat()]
        for task_id, place in roadmap_service.places(roadmap).items()
        if place.queue_from is not None and place.p50 is not None
    }
    if not dates:
        return False
    if row is None:
        row = ForecastSnapshotModel(project_id=project_id, asof=asof)
        session.add(row)
    row.taken_at, row.replan, row.payload_json = now, replan, dates
    session.flush()
    return True


def _on_reordered(event: QueueReordered) -> None:
    take(event.session, event.project_id, now=datetime.now(UTC), replan=True)


def register() -> None:
    """Подписать обработчик (идемпотентно); зовёт ``event_wiring.install()``."""
    subscribe(QueueReordered, _on_reordered)
