"""0063: удалить ``user_story.persona`` — роль истории живёт на рёбрах (RFC 42 §4.3 фаза C, PER-015).

**Не ``batch_alter_table``.** На SQLite batch пересоздаёт ``user_story``, и DROP
старой таблицы уносит по ``ON DELETE CASCADE`` все ``story_acceptance`` и
``story_link`` — та же ловушка, что у ``document`` (0035). ``op.drop_column``
без batch на SQLite ≥ 3.35 и на Postgres выдаёт один и тот же
``ALTER TABLE user_story DROP COLUMN persona``: таблица не пересоздаётся. Индексов,
представлений и триггеров на колонке нет — SQLite такой DROP не отверг бы молча,
а упал бы.

``downgrade`` возвращает колонку ``String(128) NOT NULL`` и заполняет её
производным текстом с рёбер — названия исполнителей (``acted_by``) через « / »
в порядке рёбер, как писал ``set_personas`` фазы A; истории без исполнителя —
пустая строка. Колонка добавляется с ``server_default ''`` (SQLite не добавляет
``NOT NULL`` без умолчания); на Postgres умолчание потом снимается, на SQLite
остаётся — его снятие было бы тем же пересозданием таблицы.

**Откат на Гермесе — схема вместе с кодом.** Старый код читает и пишет колонку:
сначала ``alembic downgrade -1`` **новым** кодом (или восстановить бэкап
``state.db``), потом возвращать старый образ. Старый образ на новой схеме падает на
каждом запросе к историям, а своей ревизии 0063 не знает и откатить её не может.

Revision ID: 0063_drop_story_persona
Revises: 0062_persona
Create Date: 2026-12-11
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0063_drop_story_persona"
down_revision: str | None = "0062_persona"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_MAX_TEXT = 128  # String(128) из 0003


def upgrade() -> None:
    op.drop_column("user_story", "persona")


def downgrade() -> None:
    op.add_column(
        "user_story",
        sa.Column("persona", sa.String(_MAX_TEXT), nullable=False, server_default=""),
    )
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT s.row_id, p.title FROM user_story s"
            " JOIN relation r ON r.from_uid = s.uid AND r.project_id = s.project_id"
            " JOIN persona p ON p.uid = r.to_uid AND p.project_id = s.project_id"
            " WHERE r.type = 'acted_by'"
            " ORDER BY s.row_id, r.row_id"
        )
    ).all()
    titles: dict[int, list[str]] = {}
    for row_id, title in rows:
        titles.setdefault(row_id, []).append(title)
    for row_id, names in titles.items():
        text = " / ".join(names)
        if len(text) > _MAX_TEXT:
            text = text[: _MAX_TEXT - 1] + "…"
        bind.execute(
            sa.text("UPDATE user_story SET persona = :t WHERE row_id = :id"),
            {"t": text, "id": row_id},
        )
    if bind.dialect.name != "sqlite":
        op.alter_column("user_story", "persona", server_default=None)
