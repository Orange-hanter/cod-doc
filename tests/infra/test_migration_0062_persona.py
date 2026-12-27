"""PER-001: таблица ``persona`` (RFC 42 §3.1) — миграция, уникальность, захват sync."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

from cod_doc.infra import sync_capture as cap
from cod_doc.infra import sync_registry as reg
from cod_doc.infra.db import make_engine, make_session_factory
from cod_doc.infra.models import PersonaModel, ProjectModel
from tests._alembic import run_alembic
from tests.infra.test_migration_0049_preserves_data import (
    _counts,
    _down_revision,
    _fk_violations,
    _schema,
    _seed,
)
from tests.infra.test_sync_capture import AUTHOR, ops, uid_of

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

_THIS = "0062_persona"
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
        cols = {c["name"]: c["type"] for c in inspect(engine).get_columns("persona")}
        idx = {i["name"] for i in inspect(engine).get_indexes("persona")}
    finally:
        engine.dispose()
    model = {c.name: c.type for c in PersonaModel.__table__.columns}
    assert cols.keys() == model.keys()
    for name, mtype in model.items():
        assert cols[name]._type_affinity is mtype._type_affinity, name
    assert "uq_persona_uid" in idx


def test_downgrade_is_symmetric(upgraded: tuple[Path, dict[str, int]], tmp_path: Path) -> None:
    db_path, _ = upgraded
    reference = tmp_path / "reference.db"
    run_alembic("upgrade", _PREVIOUS, db_url=f"sqlite:///{reference}")

    run_alembic("downgrade", _PREVIOUS, db_url=f"sqlite:///{db_path}")

    assert _schema(db_path) == _schema(reference)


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


def _persona(session: Session, key: str, project_id: ProjectId | None = None) -> PersonaModel:
    pid = project_id or session.query(ProjectModel).one().row_id
    row = PersonaModel(project_id=pid, key=key, title="Шеф-повар", kind="human")
    session.add(row)
    session.flush()
    return row


def test_key_is_unique_per_project(session: Session) -> None:
    pid = _persona(session, "head-chef").project_id
    other = ProjectModel(slug="q", title="Q", root_path="/tmp/q", config_json={})
    session.add(other)
    session.flush()
    _persona(session, "head-chef", other.row_id)  # другой проект — можно
    with pytest.raises(IntegrityError):
        _persona(session, "head-chef", pid)


def test_new_persona_ships_as_authored_upsert(session: Session) -> None:
    row = _persona(session, "head-chef")
    row.aliases = ["Шеф", "Chef"]
    session.commit()

    assert row.uid
    [op] = ops(session, entity_kind="persona")
    assert op["entity_uid"] == row.uid
    assert op["kind"] == "upsert"
    assert set(op["fields"]) == reg.SHIPPED_COLUMNS["persona"] - {"uid"}
    assert op["fields"]["key"] == "head-chef"
    assert op["fields"]["aliases"] == ["Шеф", "Chef"]
    assert op["fields"]["project_id"] == uid_of(session, ProjectModel, row.project_id)
