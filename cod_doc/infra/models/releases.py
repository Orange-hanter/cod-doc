"""Release — факт выкатки версии (RFC 43 §8.5, COR-054)."""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 — runtime use by Mapped[datetime]

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from cod_doc.domain.ids import ProjectId

from .base import Base, SyncUidMixin, _utcnow


class ReleaseModel(SyncUidMixin, Base):
    """Выкаченная версия; адрес в графе связей — ``release:<version>``.

    ``released_at`` — когда выкатили. Плановой даты у релиза нет. Состав —
    рёбра ``ships`` к историям и задачам.
    """

    __tablename__ = "release"
    __table_args__ = (UniqueConstraint("project_id", "version", name="uq_release_project_version"),)

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    released_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
