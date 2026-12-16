"""0067: ``user_story.queue_rank`` и ``task.queue_rank`` — единая очередь работ (COR-033).

Пространство рангов общее с ``plan.rank``: очередь держит истории, планы RFC и задачи
поддержки рядом. Ранги планов не меняются.

Бэкфилл: истории ``ready``/``in_progress``/``in_review`` и открытые задачи поддержки
(план ``stream``, без истории) встают после последнего плана проекта — по приоритету,
затем по ID. Ранг — последний ранг плана с дописанным хвостом: он больше самого ранга,
а число строк длину почти не растит.

Только ``ADD COLUMN``: пересборка таблицы на SQLite унесла бы по CASCADE детей.
Миграция — застывший снимок: ``_initial`` — копия ``cod_doc.infra.rank.initial``.

Revision ID: 0067_queue_rank
Revises: 0066_story_states
Create Date: 2026-12-16
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

import sqlalchemy as sa
from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0067_queue_rank"
down_revision: str | None = "0066_story_states"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_TABLES = ("user_story", "task")
_PRIORITY = {"critical": 0, "high": 1, "medium": 2, "low": 3}
_DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
_BASE = len(_DIGITS)


def _initial(n: int) -> list[str]:
    width = 2
    while _BASE**width < (n + 1) * _BASE:
        width += 1
    step = _BASE**width // (n + 1)
    ranks = []
    for i in range(n):
        value, digits = step * (i + 1), []
        for _ in range(width):
            value, rem = divmod(value, _BASE)
            digits.append(_DIGITS[rem])
        ranks.append("".join(reversed(digits)).rstrip("0"))
    return ranks


def upgrade() -> None:
    for table in _TABLES:
        op.add_column(table, sa.Column("queue_rank", sa.Text(), nullable=True))
    bind = op.get_bind()
    last: dict[int, str] = defaultdict(str)
    for project_id, rank in bind.exec_driver_sql(
        "SELECT project_id, rank FROM plan WHERE rank IS NOT NULL"
    ).fetchall():
        last[project_id] = max(last[project_id], rank)
    queue: dict[int, list[tuple[int, str, str, int]]] = defaultdict(list)
    for table, query in (
        (
            "user_story",
            "SELECT project_id, priority, story_id, row_id FROM user_story"
            " WHERE status IN ('ready', 'in_progress', 'in_review')",
        ),
        (
            "task",
            "SELECT t.project_id, t.priority, t.task_id, t.row_id FROM task t"
            " JOIN plan p ON p.row_id = t.plan_id"
            " WHERE p.scope = 'stream' AND t.status NOT IN ('done', 'cancelled', 'backlog')"
            " AND NOT EXISTS (SELECT 1 FROM story_link l"
            " JOIN user_story s ON s.row_id = l.story_id"
            " WHERE s.project_id = t.project_id AND l.to_kind = 'task'"
            " AND l.relation = 'implemented_by' AND l.to_ref = t.task_id)",
        ),
    ):
        for project_id, priority, ref, row_id in bind.exec_driver_sql(query).fetchall():
            queue[project_id].append((_PRIORITY.get(priority, len(_PRIORITY)), ref, table, row_id))
    for project_id, rows in queue.items():
        for (_, _, table, row_id), tail in zip(sorted(rows), _initial(len(rows)), strict=True):
            bind.execute(
                sa.text(f"UPDATE {table} SET queue_rank = :rank WHERE row_id = :row_id"),
                {"rank": last[project_id] + tail, "row_id": row_id},
            )


def downgrade() -> None:
    for table in _TABLES:
        op.drop_column(table, "queue_rank")
