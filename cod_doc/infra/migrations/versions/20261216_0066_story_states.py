"""0066: состояния истории — прежний ``accepted`` разложен на ``ready`` и ``in_progress`` (COR-033).

До этой ревизии ``accepted`` значил «требование согласовано», после — «человек
принял результат» (RFC 43 §8.3). История с начатой реализующей задачей уходит в
``in_progress``, остальные — в ``ready``. ``draft``, ``delivered`` и ``deferred``
не меняются; ``accepted`` и ``delivered`` не получает никто.

Только данные: ``user_story.status`` — ``String(16)`` без CHECK. Литералы —
застывший снимок, ревизий и событий нет (довод — в 0037).

Уезжающая колонка сменила смысл значения, поэтому ревизия открывает эпоху
синхронизации: ``accepted`` старой реплики на новой значил бы «принята».

Круг лоссовый: ``downgrade`` сводит ``ready``, ``in_progress``, ``in_review`` и
``accepted`` в один прежний ``accepted``; повторный ``upgrade`` раскладывает его
заново по задачам, и отметки «на приёмке» и «принята» пропадают.

Revision ID: 0066_story_states
Revises: 0065_plan_section_module
Create Date: 2026-12-16
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0066_story_states"
down_revision: str | None = "0065_plan_section_module"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE user_story SET status = 'in_progress' WHERE status = 'accepted' AND EXISTS ("
        "SELECT 1 FROM story_link l"
        " JOIN task t ON t.task_id = l.to_ref AND t.project_id = user_story.project_id"
        " WHERE l.story_id = user_story.row_id AND l.to_kind = 'task'"
        " AND l.relation = 'implemented_by'"
        " AND t.status IN ('in_progress', 'in-progress', 'in_review', 'done'))"
    )
    op.execute("UPDATE user_story SET status = 'ready' WHERE status = 'accepted'")


def downgrade() -> None:
    op.execute(
        "UPDATE user_story SET status = 'accepted'"
        " WHERE status IN ('ready', 'in_progress', 'in_review')"
    )
