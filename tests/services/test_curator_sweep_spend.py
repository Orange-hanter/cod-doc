"""ASI-008: прогон куратора пишет расход LLM в корзину `curator` в своей транзакции."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from cod_doc.cli import main
from cod_doc.config import Config
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import curator_sweep_service, llm_spend, repo_index_service
from cod_doc.services.ai_text import LiteReply

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.orm import sessionmaker

_PROJECT = "sweepspend"
_FM = "---\ntype: standard\nstatus: active\nowner: dakh\n---\n"
_AUTHOR = "routine:curator_sweep"


def _chooser(prompt: str) -> LiteReply:
    return LiteReply(text='{"choice": 1, "why": "переехал"}', tokens_in=100, tokens_out=20)


@pytest.fixture
def project(tmp_path: Path, isolated_cod_doc_home: Path) -> Iterator[tuple[sessionmaker, Path]]:
    root = tmp_path / _PROJECT
    (root / "guides").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "src" / "billing").mkdir(parents=True)
    (root / "src" / "billing" / "pay.py").write_text("def charge(): ...\n", encoding="utf-8")
    (root / "guides" / "install-guide.md").write_text(
        f"{_FM}# Install guide\n\nКак поставить.\n", encoding="utf-8"
    )
    (root / "alpha.md").write_text(
        f"{_FM}# Alpha\n\n## Setup\n\nСм. [гайд](install-guide.md) и [код](pay.py#charge).\n",
        encoding="utf-8",
    )
    runner = CliRunner()
    assert runner.invoke(main, ["project", "add", str(root), "--name", _PROJECT]).exit_code == 0
    assert runner.invoke(main, ["import", "docs", _PROJECT]).exit_code == 0
    entry = Config.load().get_project(_PROJECT)
    assert entry is not None
    factory, engine = db_for_entry(entry)
    with transactional(factory) as session:
        row = ProjectRepository(session).get_by_slug(_PROJECT)
        assert row is not None and row.row_id is not None
        repo_index_service.scan_project(session, project_id=row.row_id, repo_path=root)
    try:
        yield factory, root
    finally:
        engine.dispose()


def test_sweep_records_curator_bucket(project) -> None:
    factory, root = project
    with transactional(factory) as session:
        row = ProjectRepository(session).get_by_slug(_PROJECT)
        assert row is not None and row.row_id is not None
        pid = row.row_id
        report = curator_sweep_service.sweep(
            session,
            pid,
            root_path=root,
            master_path=root / "MASTER.md",
            slug=_PROJECT,
            author=_AUTHOR,
            chooser=_chooser,
        )
    assert report.llm_calls == 2

    with transactional(factory, commit=False) as session:
        assert llm_spend.usage(session, pid, bucket="curator", actor=_AUTHOR) == llm_spend.Usage(
            calls=2, tokens_in=200, tokens_out=40
        )
        assert llm_spend.usage(session, pid, bucket="assist") == llm_spend.Usage()
