"""Scenario + ScenarioStep + ScenarioLink — the authoring half of [RFC 24 §9].

These three tables are the "normalized scenario index" RFC 24 §12 defers to a
later phase. They hold intentions only; the evidence half (coverage verdicts
derived from producer output) lands in a separate ``scenario_assessment`` table
in STR-002 and joins back on ``scenario.row_id``.

``scenario_run`` и ``scenario_run_result`` (COR-046) — третье: что увидел человек,
пройдя сценарий руками. Это не вердикт RFC 24 §9 и ``scenario_assessment`` не меняет.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 — runtime use by Mapped[datetime]

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from cod_doc.domain.entities import (
    ScenarioKind,
    ScenarioLinkKind,
    ScenarioProvenance,
    ScenarioRelation,
    ScenarioRunVerdict,
    ScenarioStatus,
)
from cod_doc.domain.ids import ProjectId

from .base import Base, RankMixin, SyncUidMixin, _utcnow
from .types import StrEnumType


class ScenarioModel(RankMixin, SyncUidMixin, Base):
    __tablename__ = "scenario"
    __table_args__ = (
        UniqueConstraint("project_id", "scenario_id", name="uq_scenario_project_sid"),
        Index("ix_scenario_project_group", "project_id", "group_key", "position"),
        Index("ix_scenario_document_id", "document_id"),
        Index("ix_scenario_project_kind", "project_id", "kind"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE"), nullable=False
    )
    scenario_id: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[ScenarioKind] = mapped_column(StrEnumType(ScenarioKind, 16), nullable=False)
    group_key: Mapped[str] = mapped_column(String(64), nullable=False)

    document_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("document.row_id", ondelete="SET NULL"), nullable=True
    )
    doc_key: Mapped[str | None] = mapped_column(String(255), nullable=True)
    section_anchor: Mapped[str | None] = mapped_column(String(255), nullable=True)
    doc_content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Reserved: the module table is unused today, the document anchor above is
    # what actually groups scenarios.
    module_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("module.row_id", ondelete="SET NULL"), nullable=True
    )
    subject_ref: Mapped[str | None] = mapped_column(Text, nullable=True)

    status: Mapped[ScenarioStatus] = mapped_column(
        StrEnumType(ScenarioStatus, 16), nullable=False, default=ScenarioStatus.DRAFT
    )
    provenance: Mapped[ScenarioProvenance] = mapped_column(
        StrEnumType(ScenarioProvenance, 16), nullable=False, default=ScenarioProvenance.MANUAL
    )

    preconditions: Mapped[str] = mapped_column(Text, nullable=False)
    expected: Mapped[str] = mapped_column(Text, nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    # COR-046: кто и какой текст подтвердил. Остаётся и после снятия подтверждения
    # правкой: это «прежний текст». Действует ли оно — ``confirmation.is_confirmed``.
    confirmed_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_text: Mapped[str | None] = mapped_column(Text, nullable=True)

    author: Mapped[str] = mapped_column(String(64), nullable=False)
    created: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    steps: Mapped[list[ScenarioStepModel]] = relationship(
        back_populates="scenario",
        cascade="all, delete-orphan",
        order_by="[ScenarioStepModel.rank, ScenarioStepModel.uid, ScenarioStepModel.row_id]",
    )
    links: Mapped[list[ScenarioLinkModel]] = relationship(
        back_populates="scenario",
        cascade="all, delete-orphan",
    )


class ScenarioStepModel(RankMixin, SyncUidMixin, Base):
    __tablename__ = "scenario_step"
    __table_args__ = (
        Index("ix_scenario_step_position", "scenario_row_id", "position"),
        Index("ix_scenario_step_scenario", "scenario_row_id"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scenario_row_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("scenario.row_id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)

    scenario: Mapped[ScenarioModel] = relationship(back_populates="steps")


class ScenarioLinkModel(SyncUidMixin, Base):
    __tablename__ = "scenario_link"
    __table_args__ = (
        UniqueConstraint(
            "scenario_row_id",
            "to_kind",
            "to_ref",
            "relation",
            name="uq_scenario_link_edge",
        ),
        Index("ix_scenario_link_scenario", "scenario_row_id"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    scenario_row_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("scenario.row_id", ondelete="CASCADE"), nullable=False
    )
    to_kind: Mapped[ScenarioLinkKind] = mapped_column(
        StrEnumType(ScenarioLinkKind, 16), nullable=False
    )
    to_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    relation: Mapped[ScenarioRelation] = mapped_column(
        StrEnumType(ScenarioRelation, 32), nullable=False
    )

    scenario: Mapped[ScenarioModel] = relationship(back_populates="links")


class ScenarioRunModel(SyncUidMixin, Base):
    """Один проход человека по сценариям истории (COR-046)."""

    __tablename__ = "scenario_run"
    __table_args__ = (
        Index("ix_scenario_run_story", "story_row_id"),
        Index("ix_scenario_run_project", "project_id"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE"), nullable=False
    )
    story_row_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user_story.row_id", ondelete="CASCADE"), nullable=False
    )
    started_by: Mapped[str] = mapped_column(String(64), nullable=False)
    app_version: Mapped[str] = mapped_column(Text, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ScenarioRunResultModel(SyncUidMixin, Base):
    """Результат одного сценария в прогоне и текст, который проверяли."""

    __tablename__ = "scenario_run_result"
    __table_args__ = (
        UniqueConstraint("run_id", "scenario_row_id", name="uq_scenario_run_result"),
        Index("ix_scenario_run_result_scenario", "scenario_row_id"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("scenario_run.row_id", ondelete="CASCADE"), nullable=False
    )
    scenario_row_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("scenario.row_id", ondelete="CASCADE"), nullable=False
    )
    verdict: Mapped[ScenarioRunVerdict] = mapped_column(
        StrEnumType(ScenarioRunVerdict, 16), nullable=False
    )
    seen: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked_text: Mapped[str] = mapped_column(Text, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
