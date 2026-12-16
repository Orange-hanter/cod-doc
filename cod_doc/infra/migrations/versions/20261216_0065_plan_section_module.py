"""0065: модуль секции потокового плана — ``plan_section.module_id`` (IDE-009).

Без ``batch_alter_table``: на SQLite он пересоздаёт таблицу, и DROP старой унёс бы
все ``task`` по ``ON DELETE CASCADE``. FK на SQLite пишется руками, как в 0064.

Revision ID: 0065_plan_section_module
Revises: 0064_story_section_boundaries
Create Date: 2026-12-16
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0065_plan_section_module"
down_revision: str | None = "0064_story_section_boundaries"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MODULE_FK = "fk_plan_section_module"


def upgrade() -> None:
    if op.get_bind().dialect.name == "sqlite":
        op.execute(
            "ALTER TABLE plan_section ADD COLUMN module_id INTEGER "
            "REFERENCES story_section (row_id) ON DELETE SET NULL"
        )
    else:
        op.add_column("plan_section", sa.Column("module_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            _MODULE_FK,
            "plan_section",
            "story_section",
            ["module_id"],
            ["row_id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint(_MODULE_FK, "plan_section", type_="foreignkey")
    op.drop_column("plan_section", "module_id")
