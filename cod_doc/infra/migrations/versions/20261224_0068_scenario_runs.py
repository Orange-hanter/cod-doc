"""0068: подтверждение сценария человеком и прогоны сценариев истории (COR-046).

- ``scenario.confirmed_by/confirmed_at/confirmed_text`` — кто и какой текст
  подтвердил. Сценарии, подтверждённые до этой ревизии, остаются ``confirmed`` с
  пустой записью: кто их подтвердил, неизвестно, и сводка их подтверждёнными не
  считает.
- ``scenario_run`` — один проход человека по сценариям истории.
- ``scenario_run_result`` — результат по сценарию и текст, который проверяли.

``scenario`` — только ``ADD COLUMN``: пересборка таблицы на SQLite унесла бы по
CASCADE шаги и связи. Обе таблицы authored, ревизия открывает эпоху.

Revision ID: 0068_scenario_runs
Revises: 0067_queue_rank
Create Date: 2026-12-24
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0068_scenario_runs"
down_revision: str | None = "0067_queue_rank"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _fk(name: str, target: str) -> sa.Column[int]:
    return sa.Column(
        name, sa.Integer(), sa.ForeignKey(f"{target}.row_id", ondelete="CASCADE"), nullable=False
    )


def upgrade() -> None:
    op.add_column("scenario", sa.Column("confirmed_by", sa.String(64), nullable=True))
    op.add_column("scenario", sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("scenario", sa.Column("confirmed_text", sa.Text(), nullable=True))

    op.create_table(
        "scenario_run",
        sa.Column("row_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uid", sa.Text(), nullable=True),
        _fk("project_id", "project"),
        _fk("story_row_id", "user_story"),
        sa.Column("started_by", sa.String(64), nullable=False),
        sa.Column("app_version", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("uq_scenario_run_uid", "scenario_run", ["uid"], unique=True)
    op.create_index("ix_scenario_run_story", "scenario_run", ["story_row_id"])
    op.create_index("ix_scenario_run_project", "scenario_run", ["project_id"])

    op.create_table(
        "scenario_run_result",
        sa.Column("row_id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("uid", sa.Text(), nullable=True),
        _fk("run_id", "scenario_run"),
        _fk("scenario_row_id", "scenario"),
        sa.Column("verdict", sa.String(16), nullable=False),
        sa.Column("seen", sa.Text(), nullable=True),
        sa.Column("checked_text", sa.Text(), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("run_id", "scenario_row_id", name="uq_scenario_run_result"),
    )
    op.create_index("uq_scenario_run_result_uid", "scenario_run_result", ["uid"], unique=True)
    op.create_index("ix_scenario_run_result_scenario", "scenario_run_result", ["scenario_row_id"])


def downgrade() -> None:
    op.drop_table("scenario_run_result")
    op.drop_table("scenario_run")
    for column in ("confirmed_text", "confirmed_at", "confirmed_by"):
        op.drop_column("scenario", column)
