"""Ассистент страницы: политика, сессии, ходы, реплики (миграция 0060, RFC 37 §12.2).

Таблицы ``local``. ``seq``/``turn_no`` — append-счётчики, ранга нет; ORM-``relationship``
не объявлены: сервисы читают явными ``select``, каскад делает БД.
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003 — runtime use by Mapped[datetime]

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
    false,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from cod_doc.domain.entities import (
    AssistAccessLevel,
    AssistMessageKind,
    AssistMessageRole,
    AssistMode,
    AssistPayload,
    AssistRequesterRole,
    AssistSessionStatus,
    AssistStopped,
    AssistTargetKind,
    AssistTurnStatus,
    ContextChip,
)
from cod_doc.domain.ids import ProjectId

from .base import Base, _utcnow
from .types import StrEnumType

_OPEN_TARGET = "status = 'open' AND target_kind <> 'project'"
_ACTIVE_TURN = "status IN ('queued', 'running')"


def _counter() -> Mapped[int]:
    return mapped_column(Integer, nullable=False, default=0, server_default="0")


class AssistPolicyModel(Base):
    __tablename__ = "assist_policy"

    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE"), primary_key=True
    )
    access_level: Mapped[AssistAccessLevel] = mapped_column(
        StrEnumType(AssistAccessLevel, 16), nullable=False, default="read", server_default="read"
    )
    tokens_per_turn: Mapped[int | None] = mapped_column(Integer)
    tokens_per_day: Mapped[int | None] = mapped_column(Integer)
    tokens_per_member_day: Mapped[int | None] = mapped_column(Integer)
    changed_by: Mapped[str] = mapped_column(String(128), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class AssistSessionModel(Base):
    __tablename__ = "assist_session"
    __table_args__ = (
        UniqueConstraint("project_id", "session_id", name="uq_assist_session_id"),
        Index(
            "ux_assist_session_open_target",
            "project_id",
            "target_kind",
            "target_ref",
            unique=True,
            sqlite_where=text(_OPEN_TARGET),
            postgresql_where=text(_OPEN_TARGET),
        ),
        Index("ix_assist_session_target", "project_id", "target_kind", "target_ref", "updated_at"),
        Index("ix_assist_session_status", "status", "updated_at"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE"), nullable=False
    )
    session_id: Mapped[str] = mapped_column(String(16), nullable=False)
    target_kind: Mapped[AssistTargetKind] = mapped_column(
        StrEnumType(AssistTargetKind, 16), nullable=False
    )
    target_ref: Mapped[str] = mapped_column(String(512), nullable=False)
    target_uid: Mapped[str | None] = mapped_column(Text)
    lens: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[AssistSessionStatus] = mapped_column(
        StrEnumType(AssistSessionStatus, 16), nullable=False
    )
    author: Mapped[str] = mapped_column(String(128), nullable=False)
    title: Mapped[str] = mapped_column(String(160), nullable=False)
    summary: Mapped[str | None] = mapped_column(Text)
    context_json: Mapped[list[ContextChip]] = mapped_column(
        JSON, nullable=False, default=list, server_default=text("'[]'")
    )
    tokens_in: Mapped[int] = _counter()
    tokens_out: Mapped[int] = _counter()
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AssistTurnModel(Base):
    __tablename__ = "assist_turn"
    __table_args__ = (
        UniqueConstraint("session_id", "turn_no", name="uq_assist_turn_no"),
        Index(
            "ux_assist_turn_active",
            "session_id",
            unique=True,
            sqlite_where=text(_ACTIVE_TURN),
            postgresql_where=text(_ACTIVE_TURN),
        ),
        Index("ix_assist_turn_heartbeat", "status", "heartbeat_at"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("assist_session.row_id", ondelete="CASCADE"), nullable=False
    )
    turn_no: Mapped[int] = mapped_column(Integer, nullable=False)
    mode: Mapped[AssistMode] = mapped_column(StrEnumType(AssistMode, 16), nullable=False)
    status: Mapped[AssistTurnStatus] = mapped_column(
        StrEnumType(AssistTurnStatus, 16), nullable=False
    )
    stopped: Mapped[AssistStopped | None] = mapped_column(StrEnumType(AssistStopped, 16))
    requested_by: Mapped[str] = mapped_column(String(128), nullable=False)
    #: Ключ суточной квоты участника в ``llm_spend`` (не автор: у токена их несколько).
    spend_actor: Mapped[str] = mapped_column(String(128), nullable=False)
    requester_role: Mapped[AssistRequesterRole] = mapped_column(
        StrEnumType(AssistRequesterRole, 16), nullable=False
    )
    protocol: Mapped[str] = mapped_column(String(8), nullable=False)
    model: Mapped[str | None] = mapped_column(String(128))
    lite_model: Mapped[str | None] = mapped_column(String(128))
    steps: Mapped[int] = _counter()
    llm_calls: Mapped[int] = _counter()
    tokens_in: Mapped[int] = _counter()
    tokens_out: Mapped[int] = _counter()
    invalid_actions: Mapped[int] = _counter()
    repairs: Mapped[int] = _counter()
    cancel_requested: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=false()
    )
    error_code: Mapped[str | None] = mapped_column(String(32))
    error_detail: Mapped[str | None] = mapped_column(Text)
    run_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AssistMessageModel(Base):
    __tablename__ = "assist_message"
    __table_args__ = (
        UniqueConstraint("session_id", "seq", name="uq_assist_message_seq"),
        Index("ix_assist_message_kind", "session_id", "kind", "seq"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    session_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("assist_session.row_id", ondelete="CASCADE"), nullable=False
    )
    turn_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("assist_turn.row_id", ondelete="CASCADE")
    )
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[AssistMessageRole] = mapped_column(
        StrEnumType(AssistMessageRole, 16), nullable=False
    )
    kind: Mapped[AssistMessageKind] = mapped_column(
        StrEnumType(AssistMessageKind, 16), nullable=False
    )
    author: Mapped[str] = mapped_column(String(128), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    payload_json: Mapped[AssistPayload | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
