"""0069: запись о релизе — таблица ``release`` (RFC 43 §8.5, COR-054).

Authored-таблица, открывает эпоху синхронизации. Состав релиза — рёбра
``ships`` в ``relation``, своей таблицы-связи нет (RFC 39 §3.8). Существующие
таблицы не трогаются.

Revision ID: 0069_release
Revises: 0068_scenario_runs
Create Date: 2026-12-27
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0069_release"
down_revision: str | None = "0068_scenario_runs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "release",
        sa.Column("row_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uid", sa.Text(), nullable=True),
        sa.Column(
            "project_id",
            sa.Integer(),
            sa.ForeignKey("project.row_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("summary", sa.Text(), nullable=True),
        sa.Column("url", sa.Text(), nullable=True),
        sa.Column("created", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_updated", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "version", name="uq_release_project_version"),
    )
    op.create_index("uq_release_uid", "release", ["uid"], unique=True)


def downgrade() -> None:
    op.drop_index("uq_release_uid", table_name="release")
    op.drop_table("release")
