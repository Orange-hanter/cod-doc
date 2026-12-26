"""DEBT-012: миграция 0034 не имеет права терять критерии и связи историй.

Первая версия пересоздавала ``user_story`` через ``batch_alter_table``, и DROP
старой таблицы уносил по ``ON DELETE CASCADE`` все ``story_acceptance`` и
``story_link``. Истории при этом оставались, поэтому потерю приняли за пропуск
при переносе баз.
"""

from __future__ import annotations

import ast
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from cod_doc.infra.models import Base
from tests._alembic import run_alembic

_PREVIOUS = "0033_document_status_recoercion"
_ROWS = {"user_story": 1, "story_acceptance": 2, "story_link": 1}
_VERSIONS = Path(__file__).parents[2] / "cod_doc/infra/migrations/versions"

#: Перестройки родительских таблиц, которые уже прошли все живые базы. Список
#: только сокращается: новая миграция пишет ``ALTER TABLE … ADD/DROP COLUMN``.
_PASSED = {
    "20260425_0006_views_and_defaults.py",
    "20260503_0007_task_blocked_reason.py",
    "20260504_0009_task_normalized_title.py",
    "20260508_0014_task_checkout_and_routine.py",
    "20260508_0016_document_sha256.py",
    "20260825_0025_projection_fidelity.py",
}


def _seed(db_path: Path) -> None:
    now = datetime.now(UTC).isoformat(sep=" ")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            "INSERT INTO project (row_id, slug, title, root_path, created, updated, config_json)"
            " VALUES (1, 'p', 'P', '/tmp/p', ?, ?, '{}')",
            (now, now),
        )
        conn.execute(
            "INSERT INTO user_story (row_id, project_id, story_id, persona, narrative, status,"
            " priority, created, last_updated)"
            " VALUES (1, 1, 'US-001', 'dev', 'n', 'draft', 'high', ?, ?)",
            (now, now),
        )
        conn.executemany(
            "INSERT INTO story_acceptance (story_id, position, criterion, met) VALUES (1, ?, ?, 0)",
            [(0, "a"), (1, "b")],
        )
        conn.execute(
            "INSERT INTO story_link (story_id, to_kind, to_ref, relation)"
            " VALUES (1, 'task', 'T-1', 'implemented_by')"
        )
        conn.commit()
    finally:
        conn.close()


def _counts(db_path: Path) -> dict[str, int]:
    conn = sqlite3.connect(db_path)
    try:
        return {t: int(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]) for t in _ROWS}
    finally:
        conn.close()


def test_upgrade_and_downgrade_keep_criteria_and_links(tmp_path: Path) -> None:
    db_path = tmp_path / "seeded.db"
    db_url = f"sqlite:///{db_path}"
    run_alembic("upgrade", _PREVIOUS, db_url=db_url)
    _seed(db_path)

    run_alembic("upgrade", "0034_story_section", db_url=db_url)
    assert _counts(db_path) == _ROWS
    run_alembic("downgrade", _PREVIOUS, db_url=db_url)
    assert _counts(db_path) == _ROWS
    run_alembic("upgrade", "head", db_url=db_url)
    assert _counts(db_path) == _ROWS


def _cascade_parents() -> set[str]:
    return {
        fk.column.table.name
        for table in Base.metadata.sorted_tables
        for fk in table.foreign_keys
        if (fk.ondelete or "").upper() == "CASCADE"
    }


def _rebuilt_tables(path: Path) -> set[str]:
    return {
        node.args[0].value
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "batch_alter_table"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    }


def test_no_migration_rebuilds_a_table_with_cascade_children() -> None:
    parents = _cascade_parents()
    assert parents >= {"user_story", "document", "task"}
    rebuilding = {
        path.name for path in _VERSIONS.glob("*.py") if parents.intersection(_rebuilt_tables(path))
    }
    assert rebuilding == _PASSED, (
        "batch_alter_table на SQLite пересоздаёт таблицу, и DROP старой удаляет строки "
        "дочерних таблиц по ON DELETE CASCADE. Добавляйте колонку прямым ALTER TABLE (см. 0034)"
    )
