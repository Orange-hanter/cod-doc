"""DEBT-012: восстановление критериев и связей историй из бэкапа — через ``--emit``, как на узле."""

from __future__ import annotations

import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from cod_doc.config import Config, ProjectEntry
from cod_doc.domain.entities import (
    DocumentStatus,
    DocumentType,
    Priority,
    Project,
    StoryLinkKind,
    StoryRelation,
)
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import doc_service, story_service
from tests._alembic import run_alembic
from tests._roles import role

_SCRIPT = Path(__file__).parents[2] / "scripts" / "restore_story_rows.py"


@pytest.fixture
def damaged(tmp_path: Path, isolated_cod_doc_home: Path) -> tuple[Path, Path]:
    """Живая база без критериев и связей и её бэкап, где они есть."""
    root = tmp_path / "repo"
    live = root / ".cod-doc" / "state.db"
    live.parent.mkdir(parents=True)
    run_alembic("upgrade", "head", db_url=f"sqlite:///{live}")
    engine = make_engine(f"sqlite:///{live}")
    with transactional(make_session_factory(engine)) as session:
        project = ProjectRepository(session).add(
            Project(slug="demo", title="d", root_path=str(root))
        )
        project_id = project.row_id
        assert project_id is not None
        for key in ("kept", "gone"):
            doc_service.create(
                session,
                project_id=project_id,
                doc_key=key,
                type=DocumentType.MODULE_SPEC,
                status=DocumentStatus.DRAFT,
                title=key,
                author="t",
            )
        for story_id in ("US-001", "US-002"):
            story_service.create(
                session,
                project_id=project_id,
                story_id=story_id,
                narrative="n",
                acted_by=role(session, project_id, "dev"),
                priority=Priority.HIGH,
                author="t",
            )
            for text in ("первый", "второй"):
                story_service.add_criterion(
                    session, project_id=project_id, story_id=story_id, criterion=text, author="t"
                )
        for key in ("kept", "gone"):
            story_service.link(
                session,
                project_id=project_id,
                story_id="US-001",
                to_kind=StoryLinkKind.DOCUMENT,
                to_ref=key,
                relation=StoryRelation.SPECIFIED_IN,
                author="t",
            )
    with engine.connect() as conn:
        conn.exec_driver_sql("PRAGMA wal_checkpoint(TRUNCATE)")
    engine.dispose()
    backup = tmp_path / "backup.db"
    shutil.copyfile(live, backup)
    _sql(
        live,
        "DELETE FROM story_acceptance WHERE story_id = 1",
        "UPDATE story_acceptance SET criterion = 'новый' WHERE story_id = 2 AND position = 0",
        "DELETE FROM story_link",
        "DELETE FROM document WHERE doc_key = 'gone'",
    )
    Config().add_project(ProjectEntry(name="demo", path=str(root)))
    return live, backup


def _sql(path: Path, *statements: str) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(path)
    try:
        rows = [row for statement in statements for row in conn.execute(statement).fetchall()]
        conn.commit()
        return rows
    finally:
        conn.close()


def _run(backup: Path, *flags: str) -> str:
    emitted = subprocess.run(
        [sys.executable, str(_SCRIPT), "--emit", f"{backup}:demo"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    done = subprocess.run(
        [sys.executable, "-", *flags], input=emitted, check=False, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    return done.stdout


_CRITERIA = "SELECT story_id, position, criterion FROM story_acceptance ORDER BY 1, 2"
_LINKS = "SELECT story_id, to_kind, to_ref, relation FROM story_link"


def test_plan_writes_nothing(damaged: tuple[Path, Path]) -> None:
    live, backup = damaged
    before = _sql(live, _CRITERIA, _LINKS)
    out = _run(backup)
    assert "добавить: критериев 2, связей 1" in out
    assert "US-001 → document gone: цели больше нет" in out
    assert "US-002: критерии уже есть и отличаются" in out
    assert _sql(live, _CRITERIA, _LINKS) == before


def test_apply_restores_rows_and_is_repeatable(damaged: tuple[Path, Path]) -> None:
    live, backup = damaged
    before = _sql(live, _CRITERIA)
    assert "записано и сверено с бэкапом" in _run(backup, "--apply")
    (copy,) = live.parent.glob("state.db.before-restore-*")
    assert _sql(copy, _CRITERIA) == before
    assert _sql(live, _CRITERIA) == [
        (1, 0, "первый"),
        (1, 1, "второй"),
        (2, 0, "новый"),
        (2, 1, "второй"),
    ]
    assert _sql(live, _LINKS) == [(1, "document", "kept", "specified_in")]
    authors = _sql(live, "SELECT DISTINCT author FROM revision WHERE reason LIKE 'DEBT-012%'")
    assert authors == [("claude-restore",)]
    assert "добавить: критериев 0, связей 0" in _run(backup, "--apply")
