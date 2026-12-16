"""0064: границы продуктового модуля — три колонки ``story_section`` (COR-030).

``responsibility`` и ``out_of_scope`` — за что модуль отвечает и за что нет;
``spec_doc_id`` — документ с текущим поведением (как ``module.spec_doc_id``).

Без ``batch_alter_table``: на SQLite он пересоздаёт таблицу, и DROP старой
обнулил бы ``user_story.section_id`` по ``ON DELETE SET NULL``. FK alembic выносит
в отдельный ALTER, которого у SQLite нет, поэтому там DDL пишется руками (как 0035).

Revision ID: 0064_story_section_boundaries
Revises: 0063_drop_story_persona
Create Date: 2026-12-16
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0064_story_section_boundaries"
down_revision: str | None = "0063_drop_story_persona"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SPEC_FK = "fk_story_section_spec_doc"


def upgrade() -> None:
    op.add_column("story_section", sa.Column("responsibility", sa.Text(), nullable=True))
    op.add_column("story_section", sa.Column("out_of_scope", sa.Text(), nullable=True))
    if op.get_bind().dialect.name == "sqlite":
        op.execute(
            "ALTER TABLE story_section ADD COLUMN spec_doc_id INTEGER "
            "REFERENCES document (row_id) ON DELETE SET NULL"
        )
    else:
        op.add_column("story_section", sa.Column("spec_doc_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            _SPEC_FK, "story_section", "document", ["spec_doc_id"], ["row_id"], ondelete="SET NULL"
        )


def downgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint(_SPEC_FK, "story_section", type_="foreignkey")
    op.drop_column("story_section", "spec_doc_id")
    op.drop_column("story_section", "out_of_scope")
    op.drop_column("story_section", "responsibility")
