"""COR-033: 0067 ставит истории и поддержку за последний план и не трогает остальное."""

from __future__ import annotations

import sqlite3
from itertools import pairwise
from typing import TYPE_CHECKING

from cod_doc.domain.ids import ProjectId
from cod_doc.infra import rank
from tests._alembic import run_alembic
from tests.infra.test_migration_0049_preserves_data import (
    _counts,
    _down_revision,
    _fk_violations,
    _insert,
    _now,
    _schema,
)
from tests.infra.test_migration_0064_story_section_boundaries import _run

if TYPE_CHECKING:
    from pathlib import Path


_THIS = "0067_queue_rank"
_PREVIOUS = _down_revision(_THIS)
_PLANS = "SELECT row_id, rank FROM plan ORDER BY row_id"

#: (проект, история, статус, приоритет)
_STORIES = (
    (1, "US-001", "ready", "low"),
    (1, "US-002", "in_review", "critical"),
    (1, "US-003", "draft", "critical"),
    (1, "US-004", "accepted", "critical"),
    (1, "US-005", "in_progress", "low"),
    (2, "US-001", "ready", "medium"),
)
#: (проект, задача, план, статус, приоритет)
_TASKS = (
    (1, "WRK-001", "stream", "todo", "high"),
    (1, "WRK-002", "stream", "pending", "low"),
    (1, "WRK-003", "stream", "done", "critical"),
    (1, "WRK-004", "stream", "todo", "critical"),  # задача истории US-003
    (1, "WRK-005", "stream", "backlog", "critical"),
    (1, "RFC-001", "rfc", "todo", "critical"),
    (2, "WRK-004", "stream", "todo", "low"),  # тёзка задачи истории чужого проекта
)


def _seed(db_path: Path) -> None:
    now = _now()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        plans: dict[tuple[int, str], int] = {}
        for pid, last in ((1, "z"), (2, "a1")):
            _insert(
                conn, "project", row_id=pid, slug=f"p{pid}", title="P", root_path=f"/tmp/p{pid}",
                config_json="{}", created=now, updated=now,
            )  # fmt: skip
            for scope, place in (("rfc", last), ("stream", "5")):
                row_id = plans[pid, scope] = len(plans) + 1
                _insert(
                    conn, "plan", row_id=row_id, uid=f"p{row_id}", project_id=pid, scope=scope,
                    rank=place, created=now, last_updated=now,
                )  # fmt: skip
                _insert(
                    conn, "plan_section", row_id=row_id, uid=f"s{row_id}", plan_id=row_id,
                    letter="A", title="A", slug="A-A", position=0, rank="a1",
                )  # fmt: skip
        for i, (pid, ref, status, priority) in enumerate(_STORIES, 1):
            _insert(
                conn, "user_story", row_id=i, uid=f"u{i}", project_id=pid, story_id=ref,
                narrative="n", status=status, priority=priority, created=now, last_updated=now,
            )  # fmt: skip
        _insert(
            conn, "story_link", uid="l1", story_id=3, to_kind="task", to_ref="WRK-004",
            relation="implemented_by",
        )  # fmt: skip
        for i, (pid, ref, scope, status, priority) in enumerate(_TASKS, 1):
            _insert(
                conn, "task", row_id=i, uid=f"t{i}", project_id=pid, task_id=ref,
                plan_id=plans[pid, scope], section_id=plans[pid, scope], title="t", status=status,
                type="feature", priority=priority, created=now, last_updated=now,
            )  # fmt: skip
        conn.commit()
    finally:
        conn.close()


def _queue(db_path: Path, project_id: ProjectId) -> list[object]:
    return [
        ref
        for _, ref in _run(
            db_path,
            f"SELECT rank AS r, scope FROM plan WHERE project_id = {project_id}"
            f" UNION ALL SELECT queue_rank, story_id FROM user_story"
            f" WHERE project_id = {project_id} AND queue_rank IS NOT NULL"
            f" UNION ALL SELECT queue_rank, task_id FROM task"
            f" WHERE project_id = {project_id} AND queue_rank IS NOT NULL ORDER BY 1",
        )
    ]


def test_backfill_up_and_down_on_populated_data(tmp_path: Path) -> None:
    db_path = tmp_path / "seeded.db"
    url = f"sqlite:///{db_path}"
    run_alembic("upgrade", _PREVIOUS, db_url=url)
    _seed(db_path)
    schema, counts, plans = _schema(db_path), _counts(db_path), _run(db_path, _PLANS)

    run_alembic("upgrade", _THIS, db_url=url)
    assert _queue(db_path, ProjectId(1)) == [
        "stream", "rfc", "US-002", "WRK-001", "US-001", "US-005", "WRK-002",
    ]  # fmt: skip
    assert _queue(db_path, ProjectId(2)) == ["stream", "rfc", "US-001", "WRK-004"]
    assert _run(db_path, _PLANS) == plans
    assert (_counts(db_path), _fk_violations(db_path)) == (counts, [])
    ranks = [r for (r,) in _run(db_path, "SELECT queue_rank FROM user_story WHERE project_id = 1")]
    kept = sorted(r for r in ranks if isinstance(r, str))
    assert all(a < rank.between(a, b) < b for a, b in pairwise(kept))

    run_alembic("downgrade", _PREVIOUS, db_url=url)
    assert _schema(db_path) == schema
    assert (_counts(db_path), _run(db_path, _PLANS)) == (counts, plans)
