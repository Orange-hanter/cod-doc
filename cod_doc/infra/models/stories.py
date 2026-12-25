"""StorySection + Persona + UserStory + StoryAcceptance + StoryLink."""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 — runtime use by Mapped[datetime]
from typing import TYPE_CHECKING

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from cod_doc.domain.entities import (
    PersonaKind,
    Priority,
    StoryLinkKind,
    StoryRelation,
    UserStoryStatus,
)
from cod_doc.domain.ids import ProjectId

from .base import Base, RankMixin, SyncUidMixin, _utcnow
from .types import StrEnumType

if TYPE_CHECKING:
    from .documents import DocumentModel


class StorySectionModel(RankMixin, SyncUidMixin, Base):
    """Продуктовый модуль, в который сложены истории (ADO-143).

    Аналог ``plan_section`` для планов: даёт человеческое название, явный
    порядок и стабильный ключ. До него секция выводилась из прозы нарратива и
    на нелатинском корпусе не выводилась никогда.
    """

    __tablename__ = "story_section"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_story_section_project_key"),)

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    responsibility: Mapped[str | None] = mapped_column(Text, nullable=True)
    out_of_scope: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: Документ с текущим поведением модуля (как ``module.spec_doc_id``).
    spec_doc_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("document.row_id", ondelete="SET NULL"), nullable=True
    )

    spec_doc: Mapped[DocumentModel | None] = relationship(lazy="joined")


class PersonaModel(SyncUidMixin, Base):
    """Роль справочника проекта (RFC 42 §3.1); адрес в графе связей — ``persona:<key>``."""

    __tablename__ = "persona"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_persona_project_key"),)

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE"), nullable=False
    )
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[PersonaKind] = mapped_column(StrEnumType(PersonaKind, 16), nullable=False)
    aliases: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=list, server_default=text("'[]'")
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    created: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class UserStoryModel(SyncUidMixin, Base):
    __tablename__ = "user_story"
    # STO-018: story_id уникален в пределах проекта, а не всей БД (миграция 0047).
    __table_args__ = (
        UniqueConstraint("project_id", "story_id", name="uq_user_story_project_story_id"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE"), nullable=False
    )
    story_id: Mapped[str] = mapped_column(String(32), nullable=False)
    narrative: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[UserStoryStatus] = mapped_column(
        StrEnumType(UserStoryStatus, 16), nullable=False
    )
    priority: Mapped[Priority] = mapped_column(StrEnumType(Priority, 16), nullable=False)
    # SET NULL, а не CASCADE: удаление секции обязано осиротить историю, но не
    # удалить её вместе с критериями и связями.
    section_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("story_section.row_id", ondelete="SET NULL"), nullable=True
    )
    #: Место в очереди работ (COR-033) в одном пространстве рангов с ``plan.rank``.
    #: Не ``RankMixin``: ранг есть не у каждой истории, а соседи лежат в трёх таблицах.
    queue_rank: Mapped[str | None] = mapped_column(Text)
    created: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )

    acceptance: Mapped[list[StoryAcceptanceModel]] = relationship(
        back_populates="story",
        cascade="all, delete-orphan",
        order_by="[StoryAcceptanceModel.rank, StoryAcceptanceModel.uid, StoryAcceptanceModel.row_id]",
    )
    links: Mapped[list[StoryLinkModel]] = relationship(
        back_populates="story",
        cascade="all, delete-orphan",
    )


class StoryAcceptanceModel(RankMixin, SyncUidMixin, Base):
    __tablename__ = "story_acceptance"
    __table_args__ = (Index("ix_story_acceptance_position", "story_id", "position"),)

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    story_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user_story.row_id", ondelete="CASCADE"), nullable=False
    )
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    criterion: Mapped[str] = mapped_column(Text, nullable=False)
    met: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    #: DEBT-022: адрес замены (``<story_id>#<position>`` или ``<story_id>``);
    #: ``None`` — критерий действует и входит в покрытие.
    superseded_by: Mapped[str | None] = mapped_column(String(64), nullable=True)

    story: Mapped[UserStoryModel] = relationship(back_populates="acceptance")


class StoryLinkModel(SyncUidMixin, Base):
    __tablename__ = "story_link"

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    story_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user_story.row_id", ondelete="CASCADE"), nullable=False
    )
    to_kind: Mapped[StoryLinkKind] = mapped_column(StrEnumType(StoryLinkKind, 16), nullable=False)
    to_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    relation: Mapped[StoryRelation] = mapped_column(StrEnumType(StoryRelation, 32), nullable=False)

    story: Mapped[UserStoryModel] = relationship(back_populates="links")
