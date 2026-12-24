"""COR-046: 0068 не теряет шаги и связи сценариев ни вверх, ни вниз.

Пересоздание ``scenario`` на SQLite унесло бы их по CASCADE; на пустой БД это не видно.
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

_THIS = "0068_scenario_runs"
_PREVIOUS = _down_revision(_THIS)
_DATA = (
    "SELECT s.scenario_id, s.status, t.text, l.to_ref FROM scenario s"
    " JOIN scenario_step t ON t.scenario_row_id = s.row_id"
    " JOIN scenario_link l ON l.scenario_row_id = s.row_id ORDER BY s.row_id"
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
        for i, status in ((1, "draft"), (2, "confirmed")):
            _insert(
                conn, "scenario", row_id=i, uid=f"s{i}", project_id=1, scenario_id=f"SCN-00{i}",
                title="t", kind="happy_path", group_key="g", status=status, provenance="manual",
                preconditions="p", expected="e", position=i, author="a", created=now,
                last_updated=now,
            )  # fmt: skip
            _insert(
                conn, "scenario_step", row_id=i, uid=f"t{i}", scenario_row_id=i, position=0,
                text=f"step {i}",
            )  # fmt: skip
            _insert(
                conn, "scenario_link", row_id=i, uid=f"l{i}", scenario_row_id=i, to_kind="story",
                to_ref=f"US-00{i}", relation="verifies",
            )  # fmt: skip
        conn.commit()
    finally:
        conn.close()


def _rows(db_path: Path, sql: str) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def test_upgrade_and_downgrade_keep_steps_and_links(tmp_path: Path) -> None:
    db = tmp_path / "state.db"
    url = f"sqlite:///{db}"
    run_alembic("upgrade", _PREVIOUS, db_url=url)
    _seed(db)
    data, schema = _rows(db, _DATA), _schema(db)
    assert len(data) == 2

    run_alembic("upgrade", _THIS, db_url=url)
    assert _rows(db, _DATA) == data
    confirmed = "SELECT confirmed_by, confirmed_at, confirmed_text FROM scenario"
    assert _rows(db, confirmed) == [(None, None, None)] * 2
    assert _fk_violations(db) == []

    run_alembic("downgrade", _PREVIOUS, db_url=url)
    assert _rows(db, _DATA) == data
    assert _schema(db) == schema
