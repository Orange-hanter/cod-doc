"""Milestone — веха: результат из нескольких историй (RFC 43 §8.7, COR-040)."""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 — runtime use by Mapped[datetime]

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from cod_doc.domain.entities import MilestoneHorizon
from cod_doc.domain.ids import ProjectId

from .base import Base, SyncUidMixin, _utcnow
from .types import StrEnumType


class MilestoneModel(SyncUidMixin, Base):
    """Веха; адрес в графе связей — ``milestone:<key>``.

    Ни срока, ни отметки «достигнута» здесь нет: состояние выводит
    ``milestone_service`` из обязательных пунктов (рёбра ``requires``), а
    прогноз — таймлайн.
    """

    __tablename__ = "milestone"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_milestone_project_key"),)

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    horizon: Mapped[MilestoneHorizon] = mapped_column(
        StrEnumType(MilestoneHorizon, 16), nullable=False
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
