"""Снимок прогноза очереди (миграция 0071, RFC 36 §3.2.6, COR-056). Таблица ``local``."""

from __future__ import annotations

from datetime import date, datetime  # noqa: TC003 — runtime use by Mapped[...]

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Integer, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from cod_doc.domain.ids import ProjectId

from .base import Base


class ForecastSnapshotModel(Base):
    """Прогноз на день ``asof``, один на день; план для сравнения, не срок.

    ``replan`` — снят при перестановке очереди: с него план начинается заново.
    ``payload_json`` — ``{task_id: [начало, p50]}``, задачи без даты не входят.
    """

    __tablename__ = "forecast_snapshot"
    __table_args__ = (
        UniqueConstraint("project_id", "asof", name="uq_forecast_snapshot_project_asof"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE"), nullable=False
    )
    taken_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    asof: Mapped[date] = mapped_column(Date, nullable=False)
    replan: Mapped[bool] = mapped_column(Boolean, nullable=False)
    payload_json: Mapped[dict[str, list[str]]] = mapped_column(JSON, nullable=False)
