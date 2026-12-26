"""ADO-143: ``story_section`` + ``user_story.section_id``.

До этой миграции у истории не было ни поля секции, ни таблицы секций. Веб
выводил секцию из **прозы нарратива** — регексом, который требовал английскую
формулу ``[US-1.1 Title] As a Role, I want X, so that Y``. На нелатинском
корпусе разбор не срабатывал никогда, и все истории проекта попадали в одну
корзину «Unsorted».

``story_section`` — аналог ``plan_section`` для планов: человеческое название,
явный порядок и стабильный ключ. Ключ ограничен ``[a-z0-9-]+`` на уровне
сервиса: он подставляется в путь роута анализа секции (один сегмент URL) и в
``id``/``hx-target`` htmx-фрагмента, который уходит в ``querySelector``.

``user_story.section_id`` — nullable и ``ON DELETE SET NULL``: удаление секции
обязано осиротить историю, но не удалить её вместе с критериями и связями.
История без секции остаётся валидной и показывается отдельной группой.

**Не ``batch_alter_table``** (DEBT-012). Первая версия миграции пересоздавала
``user_story``, и DROP старой таблицы уносил по ``ON DELETE CASCADE`` все
``story_acceptance`` и ``story_link``: так 2026-09-18 их потеряли живые базы.
Базам, которые прошли ту версию, эта правка строк не вернёт — их возвращает
``scripts/restore_story_rows.py`` из бэкапа. Там внешний ключ записан на уровне
таблицы, поэтому ``downgrade`` на SQLite остановится с ошибкой, а не пересоздаст
таблицу.

Revision ID: 0034_story_section
Revises: 0033_document_status_recoercion
Create Date: 2026-09-18
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0034_story_section"
down_revision: str | None = "0033_document_status_recoercion"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_SECTION_FK = "fk_user_story_section"


def upgrade() -> None:
    op.create_table(
        "story_section",
        sa.Column("row_id", sa.Integer(), primary_key=True),
        sa.Column(
            "project_id",
            sa.Integer(),
            sa.ForeignKey("project.row_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("key", sa.String(64), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.UniqueConstraint("project_id", "key", name="uq_story_section_project_key"),
    )
    op.create_index("ix_story_section_project", "story_section", ["project_id", "position"])

    if op.get_bind().dialect.name == "sqlite":
        op.execute(
            "ALTER TABLE user_story ADD COLUMN section_id INTEGER "
            f"CONSTRAINT {_SECTION_FK} REFERENCES story_section (row_id) ON DELETE SET NULL"
        )
    else:
        op.add_column("user_story", sa.Column("section_id", sa.Integer(), nullable=True))
        op.create_foreign_key(
            _SECTION_FK,
            "user_story",
            "story_section",
            ["section_id"],
            ["row_id"],
            ondelete="SET NULL",
        )


def downgrade() -> None:
    if op.get_bind().dialect.name != "sqlite":
        op.drop_constraint(_SECTION_FK, "user_story", type_="foreignkey")
    op.execute("ALTER TABLE user_story DROP COLUMN section_id")

    op.drop_index("ix_story_section_project", table_name="story_section")
    op.drop_table("story_section")
