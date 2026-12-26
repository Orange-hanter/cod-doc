"""``StrEnumType``: член перечисления из БД, тот же DDL, чужое значение не роняет чтение."""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import Column, Integer, MetaData, String, Table, create_engine, insert, select, text
from sqlalchemy.schema import CreateTable

from cod_doc.domain.entities import TaskStatus
from cod_doc.infra.models.types import StrEnumType

_ROWS = Table(
    "row",
    MetaData(),
    Column("id", Integer, primary_key=True),
    Column("status", StrEnumType(TaskStatus, 16)),
)


@pytest.fixture
def conn():
    engine = create_engine("sqlite://")
    _ROWS.metadata.create_all(engine)
    with engine.connect() as connection:
        yield connection
    engine.dispose()


def test_reads_back_enum_member_and_stores_plain_value(conn) -> None:
    conn.execute(insert(_ROWS).values(id=1, status=TaskStatus.IN_REVIEW))
    assert conn.scalar(select(_ROWS.c.status)) is TaskStatus.IN_REVIEW
    assert conn.scalar(text("select status from row")) == "in_review"
    assert conn.scalar(select(_ROWS.c.id).where(_ROWS.c.status == "in_review")) == 1


def test_null_stays_none(conn) -> None:
    conn.execute(insert(_ROWS).values(id=1, status=None))
    assert conn.scalar(select(_ROWS.c.status)) is None


def test_unknown_stored_value_is_read_as_is_with_a_warning(conn, caplog) -> None:
    conn.execute(text("insert into row values (1, 'dnoe')"))
    with caplog.at_level(logging.WARNING, logger="cod_doc.infra"):
        assert conn.scalar(select(_ROWS.c.status)) == "dnoe"
    assert "dnoe" in caplog.text and "TaskStatus" in caplog.text


def test_ddl_matches_plain_string() -> None:
    plain = Table(
        "row", MetaData(), Column("id", Integer, primary_key=True), Column("status", String(16))
    )
    assert str(CreateTable(_ROWS)) == str(CreateTable(plain))
