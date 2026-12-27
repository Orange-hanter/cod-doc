"""COR-056: таблица ``forecast_snapshot`` — миграция на базе с данными."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import create_engine, inspect

from cod_doc.infra.models import ForecastSnapshotModel
from tests._alembic import run_alembic
from tests.infra.test_migration_0049_preserves_data import (
    _down_revision,
    _fk_violations,
    _schema,
)
from tests.infra.test_migration_0068_scenario_runs import _DATA, _rows, _seed

if TYPE_CHECKING:
    from pathlib import Path

_THIS = "0071_forecast_snapshot"
_PREVIOUS = _down_revision(_THIS)


def test_upgrade_and_downgrade_keep_neighbours(tmp_path: Path) -> None:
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
        cols = {c["name"]: c["type"] for c in inspect(engine).get_columns("forecast_snapshot")}
    finally:
        engine.dispose()
    model = {c.name: c.type for c in ForecastSnapshotModel.__table__.columns}
    assert cols.keys() == model.keys()
    for name, mtype in model.items():
        assert cols[name]._type_affinity is mtype._type_affinity, name

    run_alembic("downgrade", _PREVIOUS, db_url=db_url)
    assert _rows(db_path, _DATA) == data
    assert _schema(db_path) == schema
