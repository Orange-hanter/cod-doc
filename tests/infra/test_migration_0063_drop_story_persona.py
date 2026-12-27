"""PER-015: 0063 удаляет ``user_story.persona`` и не теряет критерии и связи историй.

``batch_alter_table`` на SQLite пересоздал бы ``user_story``, и DROP старой таблицы
унёс бы по ``ON DELETE CASCADE`` все ``story_acceptance`` и ``story_link`` (ловушка
0035). На пустой БД такая потеря не видна, поэтому данные наливаются на предыдущей
ревизии и сверяются после upgrade — тем же сидом, что у 0049/0062.
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from tests._alembic import run_alembic
from tests._json import as_json
from tests.infra.test_migration_0049_preserves_data import (
    _columns,
    _counts,
    _down_revision,
    _fk_violations,
    _insert,
    _now,
    _schema,
    _seed,
)

if TYPE_CHECKING:
    from pathlib import Path

_THIS = "0063_drop_story_persona"
_PREVIOUS = _down_revision(_THIS)


def _seed_roles(db_path: Path) -> None:
    """US-001 (из ``_seed``) — два исполнителя и адресат; US-002 — без рёбер."""
    now = _now()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("UPDATE user_story SET uid = 's1' WHERE row_id = 1")
        _insert(
            conn,
            "user_story",
            row_id=2,
            uid="s2",
            project_id=1,
            story_id="US-002",
            persona="Старый текст",
            narrative="n",
            status="draft",
            priority="low",
            created=now,
            last_updated=now,
        )
        _insert(conn, "story_acceptance", row_id=2, story_id=2, position=0, criterion="c2")
        for row_id, key, title in ((1, "head-chef", "Шеф-повар"), (2, "sous-chef", "Су-шеф")):
            _insert(
                conn,
                "persona",
                row_id=row_id,
                uid=f"p{row_id}",
                project_id=1,
                key=key,
                title=title,
                kind="human",
                aliases="[]",
                created=now,
                last_updated=now,
            )
        for row_id, type_, to_uid in ((1, "acted_by", "p2"), (2, "acted_by", "p1")):
            _insert(
                conn,
                "relation",
                row_id=row_id,
                project_id=1,
                from_kind="story",
                from_uid="s1",
                type=type_,
                to_kind="persona",
                to_uid=to_uid,
                author="human:t",
                created_at=now,
            )
        conn.commit()
    finally:
        conn.close()


def _rows(db_path: Path, sql: str) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _seeded(tmp_path: Path) -> tuple[Path, dict[str, int]]:
    db_path = tmp_path / "seeded.db"
    run_alembic("upgrade", _PREVIOUS, db_url=f"sqlite:///{db_path}")
    _seed(db_path)
    _seed_roles(db_path)
    return db_path, _counts(db_path) | {"relation": 2, "persona": 2}


def _all_counts(db_path: Path) -> dict[str, int]:
    edges = _rows(db_path, "SELECT count(*) FROM relation")[0][0]
    personas = _rows(db_path, "SELECT count(*) FROM persona")[0][0]
    return as_json(_counts(db_path) | {"relation": edges, "persona": personas})


def test_upgrade_drops_column_and_keeps_criteria_and_links(tmp_path: Path) -> None:
    db_path, seeded = _seeded(tmp_path)
    assert seeded["story_acceptance"] == 2
    assert seeded["story_link"] == 1

    run_alembic("upgrade", _THIS, db_url=f"sqlite:///{db_path}")

    assert _all_counts(db_path) == seeded, (
        "0063 потеряла критерии/связи историй: пересоздание user_story на SQLite "
        "уносит их по ON DELETE CASCADE"
    )
    assert _fk_violations(db_path) == []
    conn = sqlite3.connect(db_path)
    try:
        assert "persona" not in _columns(conn, "user_story")
    finally:
        conn.close()


def test_downgrade_restores_text_from_edges_and_upgrade_again(tmp_path: Path) -> None:
    db_path, seeded = _seeded(tmp_path)
    url = f"sqlite:///{db_path}"
    run_alembic("upgrade", _THIS, db_url=url)

    run_alembic("downgrade", _PREVIOUS, db_url=url)

    assert _all_counts(db_path) == seeded
    # Исполнители в порядке рёбер; история без рёбер — пустая строка, не старый текст.
    assert _rows(db_path, "SELECT story_id, persona FROM user_story ORDER BY row_id") == [
        ("US-001", "Су-шеф / Шеф-повар"),
        ("US-002", ""),
    ]
    info = {r[1]: r for r in _rows(db_path, "PRAGMA table_info(user_story)")}
    assert (info["persona"][2], info["persona"][3]) == ("VARCHAR(128)", 1)
    # Схема как до 0063, кроме DEFAULT '' у вернувшейся колонки: NOT NULL без
    # умолчания SQLite через ADD COLUMN не добавляет.
    reference = tmp_path / "reference.db"
    run_alembic("upgrade", _PREVIOUS, db_url=f"sqlite:///{reference}")
    assert {name for name, _ in _schema(db_path) ^ _schema(reference)} == {"user_story"}

    run_alembic("upgrade", _THIS, db_url=url)
    assert _all_counts(db_path) == seeded
