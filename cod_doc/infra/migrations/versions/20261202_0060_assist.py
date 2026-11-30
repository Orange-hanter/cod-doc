"""0060: ассистент страницы — политика, сессии, ходы, реплики (RFC 37 §12.2–§12.3).

Четыре таблицы ``local``: состояние ассистента не реплицируется. Два частичных
уникальных индекса держат инварианты на уровне БД: одна открытая сессия на
предмет (кроме ``project``) и один активный ход на сессию. Имена ``ux_…``
нужны сервису — ``is_unique_violation`` на Postgres сверяет имя ограничения.

Типы по конвенции моделей, а не по SQLite-DDL RFC: ``DateTime(timezone=True)``,
``Boolean``, ``JSON``. Колонки ``assist_turn.invalid_actions`` и ``repairs`` —
счётчики для замера (RFC 37 §22.1).

Существующие таблицы не трогаются, ``batch_alter_table`` не используется.

Revision ID: 0060_assist
Revises: 0059_llm_spend
Create Date: 2026-12-02
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0060_assist"
down_revision: str | None = "0059_llm_spend"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROJECT_FK = "project.row_id"
_OPEN_TARGET = "status = 'open' AND target_kind <> 'project'"
_ACTIVE_TURN = "status IN ('queued', 'running')"


def _counter(name: str) -> sa.Column[Any]:
    return sa.Column(name, sa.Integer(), nullable=False, server_default="0")


def upgrade() -> None:
    op.create_table(
        "assist_policy",
        sa.Column(
            "project_id",
            sa.Integer(),
            sa.ForeignKey(_PROJECT_FK, ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("access_level", sa.String(16), nullable=False, server_default="read"),
        sa.Column("tokens_per_turn", sa.Integer(), nullable=True),
        sa.Column("tokens_per_day", sa.Integer(), nullable=True),
        sa.Column("tokens_per_member_day", sa.Integer(), nullable=True),
        sa.Column("changed_by", sa.String(128), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "assist_session",
        sa.Column("row_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "project_id",
            sa.Integer(),
            sa.ForeignKey(_PROJECT_FK, ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("session_id", sa.String(16), nullable=False),
        sa.Column("target_kind", sa.String(16), nullable=False),
        sa.Column("target_ref", sa.String(512), nullable=False),
        sa.Column("target_uid", sa.Text(), nullable=True),
        sa.Column("lens", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("author", sa.String(128), nullable=False),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("context_json", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        _counter("tokens_in"),
        _counter("tokens_out"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("project_id", "session_id", name="uq_assist_session_id"),
    )
    op.create_index(
        "ux_assist_session_open_target",
        "assist_session",
        ["project_id", "target_kind", "target_ref"],
        unique=True,
        sqlite_where=sa.text(_OPEN_TARGET),
        postgresql_where=sa.text(_OPEN_TARGET),
    )
    op.create_index(
        "ix_assist_session_target",
        "assist_session",
        ["project_id", "target_kind", "target_ref", "updated_at"],
    )
    op.create_index("ix_assist_session_status", "assist_session", ["status", "updated_at"])

    op.create_table(
        "assist_turn",
        sa.Column("row_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "session_id",
            sa.Integer(),
            sa.ForeignKey("assist_session.row_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("turn_no", sa.Integer(), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("stopped", sa.String(16), nullable=True),
        sa.Column("requested_by", sa.String(128), nullable=False),
        sa.Column("spend_actor", sa.String(128), nullable=False),
        sa.Column("requester_role", sa.String(16), nullable=False),
        sa.Column("protocol", sa.String(8), nullable=False),
        sa.Column("model", sa.String(128), nullable=True),
        sa.Column("lite_model", sa.String(128), nullable=True),
        _counter("steps"),
        _counter("llm_calls"),
        _counter("tokens_in"),
        _counter("tokens_out"),
        _counter("invalid_actions"),
        _counter("repairs"),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("error_code", sa.String(32), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("run_id", sa.String(36), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("session_id", "turn_no", name="uq_assist_turn_no"),
    )
    op.create_index(
        "ux_assist_turn_active",
        "assist_turn",
        ["session_id"],
        unique=True,
        sqlite_where=sa.text(_ACTIVE_TURN),
        postgresql_where=sa.text(_ACTIVE_TURN),
    )
    op.create_index("ix_assist_turn_heartbeat", "assist_turn", ["status", "heartbeat_at"])

    op.create_table(
        "assist_message",
        sa.Column("row_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "session_id",
            sa.Integer(),
            sa.ForeignKey("assist_session.row_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "turn_id",
            sa.Integer(),
            sa.ForeignKey("assist_turn.row_id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(16), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("author", sa.String(128), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("session_id", "seq", name="uq_assist_message_seq"),
    )
    op.create_index("ix_assist_message_kind", "assist_message", ["session_id", "kind", "seq"])


def downgrade() -> None:
    op.drop_index("ix_assist_message_kind", table_name="assist_message")
    op.drop_table("assist_message")
    op.drop_index("ix_assist_turn_heartbeat", table_name="assist_turn")
    op.drop_index("ux_assist_turn_active", table_name="assist_turn")
    op.drop_table("assist_turn")
    op.drop_index("ix_assist_session_status", table_name="assist_session")
    op.drop_index("ix_assist_session_target", table_name="assist_session")
    op.drop_index("ux_assist_session_open_target", table_name="assist_session")
    op.drop_table("assist_session")
    op.drop_table("assist_policy")
