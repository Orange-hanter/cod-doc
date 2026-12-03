"""0061: ``story_acceptance.superseded_by`` — критерий снят и заменён (DEBT-022).

Критерий, который заменили другим критерием или вынесли в другую историю,
остаётся в истории как след решения, но больше не входит в знаменатель
``story_coverage`` и не держит историю вне ``delivered``. Значение — адрес
замены: ``<story_id>#<position>`` (критерий) или ``<story_id>`` (история);
``NULL`` — критерий действует.

Колонка nullable, существующие строки не трогаются; ``batch_alter_table`` не
используется (на SQLite он пересоздаёт таблицу).

Revision ID: 0061_story_acceptance_superseded
Revises: 0060_assist
Create Date: 2026-12-03
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0061_story_acceptance_superseded"
down_revision: str | None = "0060_assist"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "story_acceptance", sa.Column("superseded_by", sa.String(length=64), nullable=True)
    )


def downgrade() -> None:
    op.execute("ALTER TABLE story_acceptance DROP COLUMN superseded_by")
