"""0071: снимок прогноза — таблица ``forecast_snapshot`` (RFC 36 §3.2.6, COR-056).

Таблица local: эпоху не открывает. Существующие таблицы не трогаются.

Revision ID: 0071_forecast_snapshot
Revises: 0070_milestone
Create Date: 2026-12-27
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0071_forecast_snapshot"
down_revision: str | None = "0070_milestone"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "forecast_snapshot",
        sa.Column("row_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "project_id",
            sa.Integer(),
            sa.ForeignKey("project.row_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("taken_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("asof", sa.Date(), nullable=False),
        sa.Column("replan", sa.Boolean(), nullable=False),
        sa.Column("payload_json", sa.JSON(), nullable=False),
        sa.UniqueConstraint("project_id", "asof", name="uq_forecast_snapshot_project_asof"),
    )


def downgrade() -> None:
    op.drop_table("forecast_snapshot")
