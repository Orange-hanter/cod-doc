"""STO-022: SAVEPOINT на SQLite живёт внутри внешней транзакции.

Без хука `savepoint` из `register_sqlite_pragmas` pysqlite не шлёт BEGIN перед SAVEPOINT:
RELEASE фиксирует записанное, и откат внешней транзакции его не отменяет.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import text

from cod_doc.infra.db import make_engine, make_session_factory

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.orm import Session, sessionmaker


@pytest.fixture
def factory(tmp_path: Path) -> Iterator[sessionmaker[Session]]:
    engine = make_engine(f"sqlite:///{tmp_path / 'savepoint.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE t (x INTEGER PRIMARY KEY)"))
    yield make_session_factory(engine)
    engine.dispose()


def _count(factory: sessionmaker[Session]) -> int:
    with factory() as session:
        return int(session.execute(text("SELECT count(*) FROM t")).scalar_one())


def test_outer_rollback_undoes_released_savepoint(factory: sessionmaker[Session]) -> None:
    with factory() as session:
        with session.begin_nested():
            session.execute(text("INSERT INTO t (x) VALUES (1)"))
        session.rollback()
    assert _count(factory) == 0


def test_savepoint_rollback_undoes_only_its_part(factory: sessionmaker[Session]) -> None:
    with factory() as session:
        session.execute(text("INSERT INTO t (x) VALUES (1)"))
        savepoint = session.begin_nested()
        session.execute(text("INSERT INTO t (x) VALUES (2)"))
        savepoint.rollback()
        session.commit()
    with factory() as session:
        assert session.execute(text("SELECT x FROM t")).scalars().all() == [1]


def test_savepoint_before_any_read_or_write(factory: sessionmaker[Session]) -> None:
    """Первый же оператор сессии — SAVEPOINT; соединение ещё без транзакции."""
    with factory() as session:
        with session.begin_nested():
            session.execute(text("INSERT INTO t (x) VALUES (1)"))
        with session.begin_nested():
            session.execute(text("INSERT INTO t (x) VALUES (2)"))
        session.commit()
    assert _count(factory) == 2


@pytest.mark.skip(reason="в тестах нет Postgres-фикстуры; там SAVEPOINT вложен и без хука")
def test_outer_rollback_undoes_released_savepoint_postgres() -> None:
    """Тот же сценарий, что `test_outer_rollback_undoes_released_savepoint`."""
