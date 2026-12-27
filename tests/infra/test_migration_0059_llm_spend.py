"""ASI-002: миграция 0059 — таблица ``llm_spend`` (RFC 37 §12.2)."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from cod_doc.infra.models import LlmSpendModel
from tests._alembic import run_alembic
from tests._json import as_json
from tests.infra.test_migration_0049_preserves_data import (
    _counts,
    _down_revision,
    _fk_violations,
    _schema,
    _seed,
)

if TYPE_CHECKING:
    from pathlib import Path

_THIS = "0059_llm_spend"
_PREVIOUS = _down_revision(_THIS)


@pytest.fixture
def upgraded(tmp_path: Path) -> tuple[Path, dict[str, int]]:
    db_path = tmp_path / "seeded.db"
    db_url = f"sqlite:///{db_path}"
    run_alembic("upgrade", _PREVIOUS, db_url=db_url)
    seeded = _seed(db_path)
    run_alembic("upgrade", _THIS, db_url=db_url)
    return db_path, seeded


def test_upgrade_creates_table_and_keeps_rows(upgraded: tuple[Path, dict[str, int]]) -> None:
    db_path, seeded = upgraded
    assert _counts(db_path) == seeded
    assert _fk_violations(db_path) == []
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        pk = inspect(engine).get_pk_constraint("llm_spend")
    finally:
        engine.dispose()
    assert pk["constrained_columns"] == ["project_id", "bucket", "day", "actor"]


def test_downgrade_is_symmetric(upgraded: tuple[Path, dict[str, int]], tmp_path: Path) -> None:
    db_path, _ = upgraded
    reference = tmp_path / "reference.db"
    run_alembic("upgrade", _PREVIOUS, db_url=f"sqlite:///{reference}")

    run_alembic("downgrade", _PREVIOUS, db_url=f"sqlite:///{db_path}")

    assert _schema(db_path) == _schema(reference)


def test_project_delete_cascades(upgraded: tuple[Path, dict[str, int]]) -> None:
    db_path, _ = upgraded
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        pid = conn.execute("SELECT row_id FROM project LIMIT 1").fetchone()[0]
        conn.execute(
            "INSERT INTO llm_spend (project_id, bucket, day, actor) "
            "VALUES (?, 'assist', '2026-11-30', 'human:x')",
            (pid,),
        )
        conn.execute("DELETE FROM project WHERE row_id = ?", (pid,))
        left = conn.execute("SELECT count(*) FROM llm_spend").fetchone()[0]
    finally:
        conn.close()
    assert left == 0


def test_model_matches_migration(upgraded: tuple[Path, dict[str, int]]) -> None:
    db_path, _ = upgraded
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        cols = {c["name"]: c["type"] for c in inspect(engine).get_columns("llm_spend")}
    finally:
        engine.dispose()
    model = {c.name: c.type for c in LlmSpendModel.__table__.columns}
    assert cols.keys() == model.keys()
    for name, mtype in model.items():
        assert cols[name]._type_affinity is mtype._type_affinity, name


def test_ddl_compiles_for_postgres() -> None:
    ddl = str(CreateTable(as_json(LlmSpendModel.__table__)).compile(dialect=postgresql.dialect()))
    assert "PRIMARY KEY (project_id, bucket, day, actor)" in ddl
