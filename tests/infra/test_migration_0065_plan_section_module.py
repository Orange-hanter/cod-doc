"""IDE-009: 0065 добавляет ``plan_section.module_id`` и не теряет планы, секции и задачи.

Пересоздание ``plan_section`` на SQLite унесло бы ``task`` по ``ON DELETE CASCADE``.
На пустой БД это не видно, поэтому данные наливаются на предыдущей ревизии.
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from tests._alembic import run_alembic
from tests.infra.test_migration_0049_preserves_data import (
    _down_revision,
    _fk_violations,
    _insert,
    _now,
    _schema,
)
from tests.infra.test_migration_0064_story_section_boundaries import _run

if TYPE_CHECKING:
    from pathlib import Path

_THIS = "0065_plan_section_module"
_PREVIOUS = _down_revision(_THIS)
_ROWS = (
    "SELECT row_id, uid, scope, rank FROM plan ORDER BY row_id",
    "SELECT row_id, uid, plan_id, letter, title, slug, position, rank FROM plan_section "
    "ORDER BY row_id",
    "SELECT row_id, uid, task_id, plan_id, section_id FROM task ORDER BY row_id",
)


def _seed(db_path: Path) -> None:
    now = _now()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        _insert(
            conn, "project", row_id=1, slug="p", title="P", root_path="/tmp/p", config_json="{}",
            created=now, updated=now,
        )  # fmt: skip
        _insert(
            conn, "story_section", row_id=1, uid="m1", project_id=1, key="stock", title="Stock",
            position=0, rank="a1",
        )  # fmt: skip
        _insert(
            conn, "plan", row_id=1, uid="p1", project_id=1, scope="pl", rank="a1", created=now,
            last_updated=now,
        )  # fmt: skip
        for i, letter in ((1, "A"), (2, "B")):
            _insert(
                conn, "plan_section", row_id=i, uid=f"s{i}", plan_id=1, letter=letter, title=letter,
                slug=f"{letter}-X", position=i, rank=f"a{i}",
            )  # fmt: skip
            _insert(
                conn, "task", row_id=i, uid=f"t{i}", project_id=1, task_id=f"PL-00{i}", plan_id=1,
                section_id=i, title="t", status="todo", type="feature", priority="low",
                created=now, last_updated=now,
            )  # fmt: skip
        conn.commit()
    finally:
        conn.close()


def test_upgrade_and_downgrade_keep_plans_sections_and_tasks(tmp_path: Path) -> None:
    db_path = tmp_path / "seeded.db"
    url = f"sqlite:///{db_path}"
    run_alembic("upgrade", _PREVIOUS, db_url=url)
    _seed(db_path)
    schema = _schema(db_path)
    rows = [_run(db_path, sql) for sql in _ROWS]
    assert [len(r) for r in rows] == [1, 2, 2]

    run_alembic("upgrade", _THIS, db_url=url)
    assert [_run(db_path, sql) for sql in _ROWS] == rows
    assert _fk_violations(db_path) == []

    # FK настоящий: удаление модуля снимает привязку, секция и задачи остаются.
    _run(db_path, "UPDATE plan_section SET module_id = 1 WHERE row_id = 1")
    _run(db_path, "DELETE FROM story_section WHERE row_id = 1")
    assert _run(db_path, "SELECT module_id FROM plan_section") == [(None,), (None,)]

    run_alembic("downgrade", _PREVIOUS, db_url=url)
    assert [_run(db_path, sql) for sql in _ROWS] == rows
    assert _schema(db_path) == schema
