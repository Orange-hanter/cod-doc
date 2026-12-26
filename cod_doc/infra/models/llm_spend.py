"""Суточный журнал расхода LLM (миграция 0059, RFC 37 §12.2). Таблица ``local``."""

from __future__ import annotations

from datetime import date  # noqa: TC003 — runtime use by Mapped[date]

from sqlalchemy import Date, ForeignKey, Index, Integer, PrimaryKeyConstraint, String
from sqlalchemy.orm import Mapped, mapped_column

from cod_doc.domain.ids import ProjectId

from .base import Base


class LlmSpendModel(Base):
    """Одна строка на ``(project_id, bucket, day, actor)``; ``day`` — сутки UTC."""

    __tablename__ = "llm_spend"
    __table_args__ = (
        PrimaryKeyConstraint("project_id", "bucket", "day", "actor", name="pk_llm_spend"),
        Index("ix_llm_spend_day", "project_id", "bucket", "day"),
    )

    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE")
    )
    bucket: Mapped[str] = mapped_column(String(16))
    day: Mapped[date] = mapped_column(Date)
    actor: Mapped[str] = mapped_column(String(128))
    calls: Mapped[int] = mapped_column(Integer, server_default="0")
    tokens_in: Mapped[int] = mapped_column(Integer, server_default="0")
    tokens_out: Mapped[int] = mapped_column(Integer, server_default="0")
