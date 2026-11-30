"""0059: суточный журнал расхода LLM — таблица ``llm_spend`` (RFC 37 §12.2, §15.3).

``agent_run`` — телеметрия (ADR-012), лимит на ней строить нельзя; расход
считается отдельно: одна строка на ``(project_id, bucket, day, actor)``,
счётчики наращивает upsert (``services/llm_spend``, ASI-003).

Таблица ``local``: расход реплики не уезжает. Составной PK без ``row_id``
(как ``sync_ref``); имя ``pk_llm_spend`` задано явно — на Postgres
``is_unique_violation`` сверяет имя ограничения. ``day`` — ``Date`` (сутки UTC),
сравнение одинаково на SQLite и Postgres. Индекс ``(project_id, bucket, day)``
сохранён ради читаемого плана суточной суммы на Postgres; PK покрывает его префиксом.

Существующие таблицы не трогаются, ``batch_alter_table`` не используется.

Revision ID: 0059_llm_spend
Revises: 0058_relation_graph
Create Date: 2026-11-30
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0059_llm_spend"
down_revision: str | None = "0058_relation_graph"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROJECT_FK = "project.row_id"


def upgrade() -> None:
    op.create_table(
        "llm_spend",
        sa.Column(
            "project_id",
            sa.Integer(),
            sa.ForeignKey(_PROJECT_FK, ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("bucket", sa.String(16), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("actor", sa.String(128), nullable=False),
        sa.Column("calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tokens_in", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tokens_out", sa.Integer(), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("project_id", "bucket", "day", "actor", name="pk_llm_spend"),
    )
    op.create_index("ix_llm_spend_day", "llm_spend", ["project_id", "bucket", "day"])


def downgrade() -> None:
    op.drop_index("ix_llm_spend_day", table_name="llm_spend")
    op.drop_table("llm_spend")
