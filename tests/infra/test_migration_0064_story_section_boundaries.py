"""COR-030: 0064 добавляет границы модуля и не теряет секции и привязку историй.

Пересоздание ``story_section`` на SQLite обнулило бы ``user_story.section_id`` по
``ON DELETE SET NULL``. На пустой БД это не видно, поэтому данные наливаются на
предыдущей ревизии.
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

if TYPE_CHECKING:
    from pathlib import Path

_THIS = "0064_story_section_boundaries"
_PREVIOUS = _down_revision(_THIS)
_SECTIONS = "SELECT row_id, uid, key, title, position, rank FROM story_section ORDER BY row_id"
_STORIES = "SELECT story_id, section_id FROM user_story ORDER BY row_id"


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
            conn, "document", row_id=1, project_id=1, doc_key="spec", path="spec.md",
            type="module-spec", status="active", title="S", created=now, last_updated=now,
        )  # fmt: skip
        for i, key in ((1, "stock"), (2, "supply")):
            _insert(
                conn, "story_section", row_id=i, uid=f"s{i}", project_id=1, key=key, title=key,
                position=i, rank=f"a{i}",
            )  # fmt: skip
            _insert(
                conn, "user_story", row_id=i, uid=f"u{i}", project_id=1, story_id=f"US-00{i}",
                narrative="n", status="draft", priority="low", section_id=i, created=now,
                last_updated=now,
            )  # fmt: skip
        conn.commit()
    finally:
        conn.close()


def _run(db_path: Path, sql: str) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        rows = conn.execute(sql).fetchall()
        conn.commit()
        return rows
    finally:
        conn.close()


def test_upgrade_and_downgrade_keep_sections_and_stories(tmp_path: Path) -> None:
    db_path = tmp_path / "seeded.db"
    url = f"sqlite:///{db_path}"
    run_alembic("upgrade", _PREVIOUS, db_url=url)
    _seed(db_path)
    schema = _schema(db_path)
    sections, rows = _run(db_path, _SECTIONS), _run(db_path, _STORIES)
    assert rows == [("US-001", 1), ("US-002", 2)]

    run_alembic("upgrade", _THIS, db_url=url)
    assert (_run(db_path, _SECTIONS), _run(db_path, _STORIES)) == (sections, rows)
    assert _fk_violations(db_path) == []

    # FK настоящий: удаление документа снимает ссылку, модуль остаётся.
    _run(db_path, "UPDATE story_section SET spec_doc_id = 1, responsibility = 'r' WHERE row_id = 1")
    _run(db_path, "DELETE FROM document WHERE row_id = 1")
    bounds = "SELECT responsibility, spec_doc_id FROM story_section ORDER BY row_id"
    assert _run(db_path, bounds) == [("r", None), (None, None)]

    run_alembic("downgrade", _PREVIOUS, db_url=url)
    assert (_run(db_path, _SECTIONS), _run(db_path, _STORIES)) == (sections, rows)
    assert _schema(db_path) == schema
