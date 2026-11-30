"""Фикстуры CLI-тестов."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner

from cod_doc.cli import main
from cod_doc.config import Config
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import question_service

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture
def demo(tmp_path: Path) -> Iterator[None]:
    root = tmp_path / "demo"
    root.mkdir()
    runner = CliRunner()
    res = runner.invoke(main, ["project", "add", str(root), "--name", "demo"])
    assert res.exit_code == 0, res.output
    cfg = Config.load()  # config.yaml хранит полный дамп: env COD_DOC_* его не перебьёт
    cfg.llm_adapter, cfg.model, cfg.lite_model = "scripted", "main-m", "lite-m"
    cfg.save()
    entry = cfg.get_project("demo")
    assert entry is not None
    factory, engine = db_for_entry(entry)
    with transactional(factory) as s:
        project = ProjectRepository(s).get_by_slug("demo")
        assert project is not None and project.row_id is not None
        question_service.create(
            s, project_id=project.row_id, title="Q-001", question="?", author="human:alice",
            question_id="Q-001", owner="alice",
        )  # fmt: skip
        question_service.create(
            s, project_id=project.row_id, title="Q-002", question="?", author="human:alice",
            question_id="Q-002", owner="alice",
        )  # fmt: skip
    engine.dispose()
    yield
