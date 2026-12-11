"""0062: справочник ролей проекта — таблица ``persona`` (RFC 42 §3.1, PER-001).

Authored-таблица, открывает эпоху синхронизации. ``uq_persona_uid`` создаётся
здесь же, как ``uq_<t>_uid`` в 0049/0058. Существующие таблицы не трогаются.

Revision ID: 0062_persona
Revises: 0061_story_acceptance_superseded
Create Date: 2026-12-11
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0062_persona"
down_revision: str | None = "0061_story_acceptance_superseded"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "persona",
        sa.Column("row_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uid", sa.Text(), nullable=True),
        sa.Column(
            "project_id",
            sa.Integer(),
            sa.ForeignKey("project.row_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("aliases", sa.JSON(), nullable=False, server_default=sa.text("'[]'")),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_updated", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "key", name="uq_persona_project_key"),
    )
    op.create_index("uq_persona_uid", "persona", ["uid"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_persona_uid", table_name="persona")
    op.drop_table("persona")
