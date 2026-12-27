"""ASI-011: миграция 0060 — таблицы ассистента и частичные индексы (RFC 37 §12.2)."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.schema import CreateIndex

from cod_doc.domain.ids import ProjectId
from cod_doc.infra.models import (
    AssistMessageModel,
    AssistPolicyModel,
    AssistSessionModel,
    AssistTurnModel,
)
from cod_doc.infra.sql_helpers import is_unique_violation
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


_THIS = "0060_assist"
_PREVIOUS = _down_revision(_THIS)
_TABLES = ("assist_policy", "assist_session", "assist_turn", "assist_message")
_MODELS = (AssistPolicyModel, AssistSessionModel, AssistTurnModel, AssistMessageModel)
_NOW = "2026-12-02 10:00:00"


@pytest.fixture
def upgraded(tmp_path: Path) -> tuple[Path, dict[str, int]]:
    db_path = tmp_path / "seeded.db"
    db_url = f"sqlite:///{db_path}"
    run_alembic("upgrade", _PREVIOUS, db_url=db_url)
    seeded = _seed(db_path)
    run_alembic("upgrade", _THIS, db_url=db_url)
    return db_path, seeded


def _tables(db_path: Path) -> set[str]:
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        return set(inspect(engine).get_table_names())
    finally:
        engine.dispose()


def _session(
    conn: sqlite3.Connection, pid: ProjectId, sid: str, kind: str, ref: str, status: str
) -> int:
    cur = conn.execute(
        "INSERT INTO assist_session (project_id, session_id, target_kind, target_ref, lens, "
        "status, author, title, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (pid, sid, kind, ref, "question", status, "human:a", "t", _NOW, _NOW),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def _turn(conn: sqlite3.Connection, sess: int, no: int, status: str) -> int:
    cur = conn.execute(
        "INSERT INTO assist_turn (session_id, turn_no, mode, status, requested_by, "
        "spend_actor, requester_role, protocol, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (sess, no, "discuss", status, "human:a", "human:a", "writer", "tools", _NOW),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def _conn(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _project_id(conn: sqlite3.Connection) -> ProjectId:
    return ProjectId(conn.execute("SELECT row_id FROM project LIMIT 1").fetchone()[0])


def _violation(exc: IntegrityError, constraint: str, table: str, cols: tuple[str, ...]) -> bool:
    return is_unique_violation(exc, constraint=constraint, table=table, columns=cols)


def test_upgrade_keeps_rows_and_creates_tables(upgraded: tuple[Path, dict[str, int]]) -> None:
    db_path, seeded = upgraded
    assert _counts(db_path) == seeded
    assert _fk_violations(db_path) == []
    assert set(_TABLES) <= _tables(db_path)


def test_downgrade_is_symmetric(upgraded: tuple[Path, dict[str, int]], tmp_path: Path) -> None:
    db_path, _ = upgraded
    reference = tmp_path / "reference.db"
    run_alembic("upgrade", _PREVIOUS, db_url=f"sqlite:///{reference}")

    run_alembic("downgrade", _PREVIOUS, db_url=f"sqlite:///{db_path}")

    assert _schema(db_path) == _schema(reference)


def test_second_open_session_on_target_is_rejected(
    upgraded: tuple[Path, dict[str, int]],
) -> None:
    db_path, _ = upgraded
    conn = _conn(db_path)
    try:
        pid = _project_id(conn)
        first = _session(conn, pid, "AS-001", "question", "Q-021", "open")
        with pytest.raises(sqlite3.IntegrityError) as raised:
            _session(conn, pid, "AS-002", "question", "Q-021", "open")
        assert "assist_session.project_id, assist_session.target_kind" in str(raised.value)
        # is_unique_violation работает с SQLAlchemy-обёрткой над тем же исключением
        wrapped = IntegrityError("INSERT", {}, raised.value)
        assert _violation(
            wrapped,
            "ux_assist_session_open_target",
            "assist_session",
            ("project_id", "target_kind", "target_ref"),
        )
        # закрытая первая — вставка проходит
        conn.execute("UPDATE assist_session SET status='closed' WHERE row_id=?", (first,))
        _session(conn, pid, "AS-002", "question", "Q-021", "open")
        # для project индекс не действует
        _session(conn, pid, "AS-003", "project", "", "open")
        _session(conn, pid, "AS-004", "project", "", "open")
    finally:
        conn.close()


def test_second_active_turn_is_rejected(upgraded: tuple[Path, dict[str, int]]) -> None:
    db_path, _ = upgraded
    conn = _conn(db_path)
    try:
        sess = _session(conn, _project_id(conn), "AS-001", "adr", "ADR-001", "open")
        first = _turn(conn, sess, 1, "queued")
        with pytest.raises(sqlite3.IntegrityError) as raised:
            _turn(conn, sess, 2, "running")
        wrapped = IntegrityError("INSERT", {}, raised.value)
        assert _violation(wrapped, "ux_assist_turn_active", "assist_turn", ("session_id",))
        conn.execute("UPDATE assist_turn SET status='done' WHERE row_id=?", (first,))
        _turn(conn, sess, 2, "running")
    finally:
        conn.close()


def test_cascade_on_session_and_project_delete(upgraded: tuple[Path, dict[str, int]]) -> None:
    db_path, _ = upgraded
    conn = _conn(db_path)
    try:
        pid = _project_id(conn)
        sess = _session(conn, pid, "AS-001", "adr", "ADR-001", "open")
        turn = _turn(conn, sess, 1, "done")
        conn.execute(
            "INSERT INTO assist_message (session_id, turn_id, seq, role, kind, author, body, "
            "created_at) VALUES (?,?,?,?,?,?,?,?)",
            (sess, turn, 1, "user", "text", "human:a", "hi", _NOW),
        )
        conn.execute(
            "INSERT INTO assist_policy (project_id, changed_by, changed_at) VALUES (?,?,?)",
            (pid, "human:a", _NOW),
        )
        conn.execute("DELETE FROM assist_session WHERE row_id=?", (sess,))
        for table in ("assist_turn", "assist_message"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
        _session(conn, pid, "AS-002", "adr", "ADR-002", "open")
        conn.execute("DELETE FROM project WHERE row_id=?", (pid,))
        for table in ("assist_policy", "assist_session"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    finally:
        conn.close()


def test_partial_indexes_compile_for_postgres() -> None:
    def ddl(model: type, name: str) -> str:
        (idx,) = [i for i in model.__table__.indexes if i.name == name]  # type: ignore[attr-defined]
        return str(CreateIndex(idx).compile(dialect=postgresql.dialect()))

    session_ddl = ddl(AssistSessionModel, "ux_assist_session_open_target")
    assert "WHERE status = 'open' AND target_kind <> 'project'" in session_ddl
    assert "WHERE status IN ('queued', 'running')" in ddl(AssistTurnModel, "ux_assist_turn_active")


def test_models_match_migration(upgraded: tuple[Path, dict[str, int]]) -> None:
    db_path, _ = upgraded
    engine = create_engine(f"sqlite:///{db_path}")
    try:
        insp = inspect(engine)
        for model in _MODELS:
            table = as_json(model.__table__)
            cols = {c["name"]: c for c in insp.get_columns(table.name)}
            assert cols.keys() == {c.name for c in table.columns}, table.name
            for col in table.columns:
                assert cols[col.name]["nullable"] == col.nullable or col.primary_key, col.name
                assert cols[col.name]["type"]._type_affinity is col.type._type_affinity, col.name
            reflected = {
                (i["name"], tuple(i["column_names"]))
                for i in insp.get_indexes(table.name)
                if i["unique"]
            }
            declared = {
                (i.name, tuple(c.name for c in i.columns)) for i in table.indexes if i.unique
            }
            assert declared <= reflected, table.name
    finally:
        engine.dispose()
