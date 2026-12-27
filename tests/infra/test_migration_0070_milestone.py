"""COR-040: таблица ``milestone`` — миграция, уникальность, захват sync."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

from cod_doc.domain.entities import MilestoneHorizon
from cod_doc.infra import sync_capture as cap
from cod_doc.infra import sync_registry as reg
from cod_doc.infra.db import make_engine, make_session_factory
from cod_doc.infra.models import MilestoneModel, ProjectModel
from tests._alembic import run_alembic
from tests.infra.test_migration_0049_preserves_data import (
    _down_revision,
    _fk_violations,
    _schema,
)
from tests.infra.test_migration_0068_scenario_runs import _DATA, _rows, _seed
from tests.infra.test_sync_capture import AUTHOR, ops, uid_of

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.orm import Session

_THIS = "0070_milestone"
_PREVIOUS = _down_revision(_THIS)


def test_upgrade_and_downgrade_keep_neighbours(tmp_path: Path) -> None:
    """На базе с данными: таблица появляется и уходит, остальное не тронуто."""
    db_path = tmp_path / "seeded.db"
    db_url = f"sqlite:///{db_path}"
    run_alembic("upgrade", _PREVIOUS, db_url=db_url)
    _seed(db_path)
    data, schema = _rows(db_path, _DATA), _schema(db_path)
    assert data

    run_alembic("upgrade", _THIS, db_url=db_url)
    assert _rows(db_path, _DATA) == data
    assert _fk_violations(db_path) == []
    engine = create_engine(db_url)
    try:
        cols = {c["name"]: c["type"] for c in inspect(engine).get_columns("milestone")}
        idx = {i["name"] for i in inspect(engine).get_indexes("milestone")}
    finally:
        engine.dispose()
    model = {c.name: c.type for c in MilestoneModel.__table__.columns}
    assert cols.keys() == model.keys()
    for name, mtype in model.items():
        assert cols[name]._type_affinity is mtype._type_affinity, name
    assert "uq_milestone_uid" in idx

    run_alembic("downgrade", _PREVIOUS, db_url=db_url)
    assert _rows(db_path, _DATA) == data
    assert _schema(db_path) == schema


@pytest.fixture
def session(tmp_path: Path):
    url = f"sqlite:///{tmp_path / 'p.db'}"
    run_alembic("upgrade", "head", db_url=url)
    engine = make_engine(url)
    with make_session_factory(engine)() as s:
        cap.set_author(s, AUTHOR)
        project = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
        s.add(project)
        s.flush()
        yield s
    engine.dispose()


def _milestone(session: Session, key: str, project_id: int | None = None) -> MilestoneModel:
    pid = project_id or session.query(ProjectModel).one().row_id
    row = MilestoneModel(project_id=pid, key=key, title="T", horizon=MilestoneHorizon.NOW)
    session.add(row)
    session.flush()
    return row


def test_key_is_unique_per_project(session: Session) -> None:
    pid = _milestone(session, "v1").project_id
    other = ProjectModel(slug="q", title="Q", root_path="/tmp/q", config_json={})
    session.add(other)
    session.flush()
    _milestone(session, "v1", other.row_id)  # другой проект — можно
    with pytest.raises(IntegrityError):
        _milestone(session, "v1", pid)


def test_new_milestone_ships_as_authored_upsert(session: Session) -> None:
    row = _milestone(session, "v1")
    session.commit()

    assert row.uid
    [op] = ops(session, entity_kind="milestone")
    assert op["entity_uid"] == row.uid
    assert op["kind"] == "upsert"
    assert set(op["fields"]) == reg.SHIPPED_COLUMNS["milestone"] - {"uid"}
    assert op["fields"]["key"] == "v1"
    assert op["fields"]["project_id"] == uid_of(session, ProjectModel, row.project_id)
