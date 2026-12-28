"""DEBT-105: запись индекса принадлежит одному файлу одного проекта.

Коллекция chroma одна на все проекты узла; здесь она настоящая, эмбеддер — ``mock``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner
from sqlalchemy import select

from cod_doc.cli import main
from cod_doc.config import Config
from cod_doc.core import reindex
from cod_doc.core.embeddings import EmbeddingSettings
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.infra.models import DocumentModel, ProjectModel, SectionModel
from cod_doc.services import context_service
from cod_doc.services.link_service import semantic

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from cod_doc.core.reindex import ReindexResult

_SETTINGS = EmbeddingSettings(backend="mock")


@pytest.fixture(autouse=True)
def config(tmp_path: Path, isolated_cod_doc_home: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setattr(reindex, "_client_cache", {})
    cfg = Config.load()
    cfg.embedding_backend = "mock"
    cfg.chroma_path = str(tmp_path / "chroma")
    cfg.save()
    return cfg


def _project(root: Path, files: Mapping[str, str]) -> Path:
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {path.stem}\n\n## Раздел\n\n{body}\n", "utf-8")
    return root


def _reindex(root: Path, cfg: Config) -> ReindexResult:
    return reindex.reindex_project(
        root, cfg.chroma_path, _SETTINGS, refuse=lambda _f: None, clean=lambda t: t
    )


def _records(cfg: Config) -> set[tuple[str, str]]:
    metas = reindex.get_collection(cfg.chroma_path, _SETTINGS).get(include=["metadatas"])
    return {(str(m["project"]), str(m["path"])) for m in metas["metadatas"] or []}


def test_same_path_in_two_projects_gives_two_records(tmp_path: Path, config: Config) -> None:
    a = _project(tmp_path / "a", {"docs/x.md": "текст а"})
    b = _project(tmp_path / "b", {"docs/x.md": "текст б"})

    _reindex(a, config)
    _reindex(b, config)

    assert _records(config) == {(str(a), "docs/x.md"), (str(b), "docs/x.md")}


def test_paths_that_differ_only_by_a_separator_give_two_records(
    tmp_path: Path, config: Config
) -> None:
    files = {"docs/x_y.md": "1", "docs/x/y.md": "2", "docs/x.y.md": "3"}
    root = _project(tmp_path / "a", files)

    assert _reindex(root, config)["indexed"] == 3
    assert _records(config) == {(str(root), name) for name in files}


def test_file_of_a_nested_project_has_its_own_record(tmp_path: Path, config: Config) -> None:
    inner = _project(tmp_path / "a" / "docs" / "p", {"docs/x.md": "вложенный"})
    outer = tmp_path / "a"

    _reindex(outer, config)
    _reindex(inner, config)

    assert _records(config) == {(str(outer), "docs/p/docs/x.md"), (str(inner), "docs/x.md")}


def test_records_with_the_old_id_leave_on_reindex(tmp_path: Path, config: Config) -> None:
    root = _project(tmp_path / "a", {"docs/x.md": "текст"})
    coll = reindex.get_collection(config.chroma_path, _SETTINGS)
    old = {"path": "docs/x.md", "hash": "0", "project": str(root)}
    coll.upsert(ids=["doc:docs_x_md"], documents=["старый"], metadatas=[old])

    result = _reindex(root, config)

    assert (result["indexed"], result["removed"]) == (1, 1)
    assert coll.get()["documents"] == ["# x\n\n## Раздел\n\nтекст\n"]


def test_search_of_a_project_ignores_the_same_path_elsewhere(
    tmp_path: Path, config: Config
) -> None:
    """Чужой ``docs/x.md`` не попадает в L3 и не становится ссылкой на свой ``docs/x``."""
    mine = _project(tmp_path / "mine", {"docs/x.md": "свой текст", "docs/from.md": "источник"})
    runner = CliRunner()
    assert runner.invoke(main, ["project", "add", str(mine), "--name", "mine"]).exit_code == 0
    assert runner.invoke(main, ["import", "docs", "mine"]).exit_code == 0
    foreign = _project(tmp_path / "foreign", {"docs/x.md": "чужой текст"})
    _reindex(foreign, config)

    entry = Config.load().get_project("mine")
    assert entry is not None
    factory, engine = db_for_entry(entry)
    try:
        with transactional(factory) as session:
            pid = session.scalars(select(ProjectModel.row_id)).one()
            section = session.scalars(
                select(SectionModel.row_id)
                .join(DocumentModel, DocumentModel.row_id == SectionModel.document_id)
                .where(DocumentModel.doc_key == "docs/from")
            ).one()

            def _found() -> tuple[set[str], list[str]]:
                links = semantic.suggest_for_section(
                    session, section, Config.load(), project_id=pid, threshold=-1.0, dry_run=True
                )
                hits = context_service._semantic_hits(session, pid, "document", "docs/x", "икс")
                return {str(s["to_doc_key"]) for s in links}, sorted(h["path"] for h in hits)

            assert _found() == (set(), [])
            _reindex(mine, config)
            assert _found() == ({"docs/x"}, ["docs/from.md", "docs/x.md"])
    finally:
        engine.dispose()
