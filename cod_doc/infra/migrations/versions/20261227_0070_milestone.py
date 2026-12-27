"""0070: веха — таблица ``milestone`` (RFC 43 §8.7, COR-040).

Authored-таблица, открывает эпоху синхронизации. Даты у вехи нет, состав —
рёбра ``requires``/``includes`` в ``relation``. Существующие таблицы не трогаются.

Revision ID: 0070_milestone
Revises: 0069_release
Create Date: 2026-12-27
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0070_milestone"
down_revision: str | None = "0069_release"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "milestone",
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
        sa.Column("horizon", sa.String(16), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_updated", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "key", name="uq_milestone_project_key"),
    )
    op.create_index("uq_milestone_uid", "milestone", ["uid"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_milestone_uid", table_name="milestone")
    op.drop_table("milestone")
