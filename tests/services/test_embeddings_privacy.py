"""DEBT-103: закрытые документы и секреты не уходят эмбеддеру.

Проверяются тексты, которые получил адаптер: chroma настоящая, эмбеддер — ``mock``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from sqlalchemy import select, text

from cod_doc.agent.tools import ToolExecutor
from cod_doc.cli import main
from cod_doc.config import Config
from cod_doc.core import reindex
from cod_doc.core.embeddings import EmbeddingSettings
from cod_doc.core.embeddings.mock import MockEmbeddingAdapter
from cod_doc.core.project import Project
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.infra.models import DocumentModel, SectionModel
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import context_service, doc_privacy
from cod_doc.services.link_service import semantic
from tests._json import as_json

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from pathlib import Path

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.core.embeddings.base import EmbeddingBatch
    from cod_doc.domain.ids import ProjectId

_SLUG = "embpriv"
#: Секреты подряд: обрезка попадает внутрь одного из них.
_WALL = f"{'ghp_' + 'Q' * 36} " * 400
_OWN = "ВНУТР-4711"
_FM = "---\ntype: guide\nstatus: active\nowner: dakh\nsensitivity: {}\n---\n"


def _write(root: Path, name: str, label: str = "internal", body: str = "") -> None:
    path = root / "docs" / f"{name}.md"
    path.write_text(f"{_FM.format(label)}# {name}\n\n## Раздел\n\nтело-{name} {body}\n", "utf-8")


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Все тексты, дошедшие до эмбеддера."""
    texts: list[str] = []
    embed = MockEmbeddingAdapter.embed

    def _record(self: MockEmbeddingAdapter, batch: Sequence[str]) -> EmbeddingBatch:
        texts.extend(batch)
        return embed(self, batch)

    monkeypatch.setattr(MockEmbeddingAdapter, "embed", _record)
    monkeypatch.setattr(reindex, "_client_cache", {})
    return texts


@pytest.fixture
def root(tmp_path: Path, isolated_cod_doc_home: Path) -> Path:
    root = tmp_path / _SLUG
    (root / "docs").mkdir(parents=True)
    _write(root, "open", body=f"{_OWN} {_WALL}")
    _write(root, "secret", "restricted")
    _write(root, "hidden")
    _write(root, "byfile")
    (root / ".cod-doc").mkdir()
    (root / ".cod-doc" / "llm-ignore").write_text("doc:docs/hidden\ndocs/byfile.md\n", "utf-8")
    runner = CliRunner()
    assert runner.invoke(main, ["project", "add", str(root), "--name", _SLUG]).exit_code == 0
    assert runner.invoke(main, ["import", "docs", _SLUG]).exit_code == 0
    cfg = Config.load()
    cfg.privacy.mask = [r"ВНУТР-\d+"]
    cfg.embedding_backend = "mock"
    cfg.chroma_path = str(tmp_path / "chroma")
    cfg.save()
    return root


@pytest.fixture
def factory(root: Path) -> Iterator[sessionmaker[Session]]:
    entry = Config.load().get_project(_SLUG)
    assert entry is not None
    factory, engine = db_for_entry(entry)
    try:
        yield factory
    finally:
        engine.dispose()


def _executor() -> ToolExecutor:
    cfg = Config.load()
    entry = cfg.get_project(_SLUG)
    assert entry is not None
    return ToolExecutor(
        Project(entry), chroma_path=cfg.chroma_path, embedding=EmbeddingSettings(backend="mock")
    )


def _reindex() -> dict[str, object]:
    return as_json(_executor()._tool_reindex_project())


def _pid(session: Session) -> ProjectId:
    row = ProjectRepository(session).get_by_slug(_SLUG)
    assert row is not None and row.row_id is not None
    return row.row_id


def _names(texts: Sequence[str]) -> set[str]:
    return {n for n in ("open", "secret", "hidden", "byfile") if f"тело-{n}" in "".join(texts)}


def _indexed() -> set[str]:
    cfg = Config.load()
    coll = reindex.get_collection(cfg.chroma_path, EmbeddingSettings(backend="mock"))
    return {str(m["path"]) for m in coll.get(include=["metadatas"])["metadatas"] or []}


def _section(session: Session, key: str) -> int:
    return session.scalars(
        select(SectionModel.row_id)
        .join(DocumentModel, DocumentModel.row_id == SectionModel.document_id)
        .where(DocumentModel.doc_key == key)
    ).one()


def test_reindex_sends_only_open_files_under_the_mask(root: Path, sent: list[str]) -> None:
    result = _reindex()

    assert (result["indexed"], result["closed"], result["errors"]) == (1, 3, [])
    assert _names(sent) == {"open"}
    assert "ghp_" not in "".join(sent)
    assert _OWN not in "".join(sent)


def test_reindex_removes_what_was_closed_or_deleted_later(root: Path, sent: list[str]) -> None:
    """Индекс, построенный до правил: закрытое уходит из него первой же переиндексацией."""
    ignore = root / ".cod-doc" / "llm-ignore"
    rules = ignore.read_text("utf-8")
    ignore.write_text("", "utf-8")
    _write(root, "gone")
    _reindex()
    assert _indexed() == {f"docs/{n}.md" for n in ("open", "hidden", "byfile", "gone")}

    ignore.write_text(rules, "utf-8")
    (root / "docs" / "gone.md").unlink()
    result = _reindex()

    assert result["removed"] == 3
    assert _indexed() == {"docs/open.md"}


def test_reindex_reports_a_file_it_could_not_check(
    root: Path, sent: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сбой проверки одного файла: он назван, не отправлен и убран из индекса."""
    _write(root, "broken")
    _reindex()
    assert "docs/broken.md" in _indexed()
    sent.clear()
    file_gate = doc_privacy.file_gate

    def _gate(*args: Any) -> Callable[[Path], object]:
        check = file_gate(*args)

        def _check(file: Path) -> object:
            if file.name == "broken.md":
                raise OSError("нет доступа")
            return check(file)

        return _check

    monkeypatch.setattr(doc_privacy, "file_gate", _gate)

    result = _reindex()

    assert result["indexed"] == 1
    assert ["broken.md: нет доступа" in e for e in as_json(result["errors"])] == [True]
    assert "тело-broken" not in "".join(sent)
    assert _indexed() == {"docs/open.md"}


def test_reindex_keeps_other_projects(root: Path, sent: list[str]) -> None:
    cfg = Config.load()
    coll = reindex.get_collection(cfg.chroma_path, EmbeddingSettings(backend="mock"))
    coll.upsert(ids=["doc:other"], documents=["чужой"], metadatas=[{"path": "x", "project": "/q"}])

    _reindex()

    assert _indexed() == {"docs/open.md", "x"}


def test_reindex_without_a_project_in_the_db_sends_nothing(
    root: Path, sent: list[str], factory: sessionmaker[Session]
) -> None:
    """Меток документов не узнать — ошибка, а не индексация без правил."""
    with transactional(factory) as session:
        session.execute(text("UPDATE project SET slug = 'другой'"))

    assert "error" in _reindex()
    assert sent == []


@pytest.mark.parametrize(
    ("key", "asked"), [("open", True), ("secret", False), ("hidden", False), ("byfile", False)]
)
def test_link_suggestion_query(
    root: Path, sent: list[str], factory: sessionmaker[Session], key: str, asked: bool
) -> None:
    _reindex()
    sent.clear()

    with transactional(factory) as session:
        semantic.suggest_for_section(
            session, _section(session, f"docs/{key}"), Config.load(), project_id=_pid(session)
        )

    assert bool(sent) is asked
    assert _names(sent) == ({key} if asked else set())
    assert "ghp_" not in "".join(sent)
    assert _OWN not in "".join(sent)


@pytest.mark.parametrize(
    ("key", "asked"), [("open", True), ("secret", False), ("hidden", False), ("byfile", False)]
)
def test_context_search_query(
    root: Path, sent: list[str], factory: sessionmaker[Session], key: str, asked: bool
) -> None:
    """Запрос L3 — заголовок цели: он уходит эмбеддеру так же, как тело."""
    _reindex()
    sent.clear()

    with transactional(factory) as session:
        session.execute(
            text("UPDATE document SET title = :t WHERE doc_key = :k"),
            {"t": f"Заголовок {_OWN} {_WALL}", "k": f"docs/{key}"},
        )
        packet = context_service.context_get(
            session, _pid(session), "document", f"docs/{key}", depth="L3", token_budget=100_000
        )

    assert packet["meta"]["effective_depth"] == "L3"
    assert [t[:9] for t in sent] == (["Заголовок"] if asked else [])
    assert "ghp_" not in "".join(sent)
    assert _OWN not in "".join(sent)


def test_agent_search_query_is_masked(root: Path, sent: list[str]) -> None:
    _executor()._tool_search_documents(f"где {_OWN} и {_WALL[:40]}")

    assert sent == ["где [masked:custom] и [masked:github_pat]"]


def test_document_without_a_file_is_not_closed_by_path_rules(
    root: Path, sent: list[str], factory: sessionmaker[Session]
) -> None:
    _reindex()
    sent.clear()

    with transactional(factory) as session:
        session.execute(text("UPDATE document SET path = '' WHERE doc_key = 'docs/open'"))
        semantic.suggest_for_section(
            session, _section(session, "docs/open"), Config.load(), project_id=_pid(session)
        )

    assert _names(sent) == {"open"}


def test_document_behind_a_symlink_follows_the_rule_of_its_target(
    root: Path, sent: list[str], factory: sessionmaker[Session]
) -> None:
    """Документ импортирован по ссылке, а правило стоит на настоящем файле."""
    (root / "private").mkdir()
    (root / "docs" / "open.md").rename(root / "private" / "real.md")
    (root / "docs" / "open.md").symlink_to(root / "private" / "real.md")
    _reindex()
    sent.clear()

    with transactional(factory) as session:
        section, pid = _section(session, "docs/open"), _pid(session)
        semantic.suggest_for_section(session, section, Config.load(), project_id=pid)
        assert _names(sent) == {"open"}
        sent.clear()
        with (root / ".cod-doc" / "llm-ignore").open("a", encoding="utf-8") as rules:
            rules.write("private/\n")
        semantic.suggest_for_section(session, section, Config.load(), project_id=pid)

    assert sent == []


@pytest.mark.parametrize("alias", ["symlink", "key"])
@pytest.mark.parametrize("closing", ["label", "doc-rule"])
def test_second_document_of_a_closed_file_is_closed(
    root: Path, sent: list[str], factory: sessionmaker[Session], alias: str, closing: str
) -> None:
    """DEBT-107: на файл два документа, закрыт один — текст второго тоже никуда не идёт."""
    if alias == "symlink":
        (root / "docs" / "twin.md").symlink_to(root / "docs" / "open.md")
        assert CliRunner().invoke(main, ["import", "docs", _SLUG]).exit_code == 0
    else:  # прежний импорт папки: ключ и путь без docs/
        with transactional(factory) as session:
            session.execute(
                text(
                    "UPDATE document SET doc_key = 'open', path = 'open.md' "
                    "WHERE doc_key = 'docs/byfile'"
                )
            )
    twin = "docs/twin" if alias == "symlink" else "open"
    cfg = Config.load()
    with transactional(factory) as session:
        pid = _pid(session)
        both = {twin, "docs/open"}
        assert (
            doc_privacy.closed_keys(session, pid, both, doc_privacy.policy_for(session, pid, cfg))
            == set()
        )

        if closing == "label":
            session.execute(
                text("UPDATE document SET sensitivity = 'restricted' WHERE doc_key = :k"),
                {"k": twin},
            )
        else:
            cfg.privacy.ignore = {_SLUG: [f"doc:{twin}"]}
        policy = doc_privacy.policy_for(session, pid, cfg)

        assert doc_privacy.closed_keys(session, pid, both, policy) == both
        assert doc_privacy.closed_keys(session, pid, {"docs/open"}, policy) == {"docs/open"}
        semantic.suggest_for_section(session, _section(session, "docs/open"), cfg, project_id=pid)
        gate = doc_privacy.file_gate(session, pid, root, policy)
        assert gate(root / "docs" / "open.md") is not None
    assert sent == []


def test_link_backfill_check_reads_only_closed_documents(
    root: Path, factory: sessionmaker[Session]
) -> None:
    """Без правил ``doc:`` запрос отбирает закрытые меткой, а не читает весь проект."""
    (root / ".cod-doc" / "llm-ignore").write_text("docs/byfile.md\n", "utf-8")
    with transactional(factory) as session:
        pid = _pid(session)
        policy = doc_privacy.policy_for(session, pid, Config.load())
        doc = session.scalars(select(DocumentModel).where(DocumentModel.doc_key == "docs/open"))
        gate, first = doc_privacy.doc_gate(session, pid, policy), doc.one()
        rows: list[str] = []
        with patch.object(doc_privacy, "_key_refusal", side_effect=lambda k, *_a: rows.append(k)):
            assert gate(first) is None

    assert rows == ["docs/open", "docs/secret"]


def test_path_rule_closes_a_document_with_a_legacy_path(
    root: Path, factory: sessionmaker[Session]
) -> None:
    """Прежний импорт папки: путь в базе без ``docs/``, а правило стоит на настоящем файле."""
    with transactional(factory) as session:
        session.execute(
            text("UPDATE document SET doc_key = 'byfile', path = 'byfile.md' WHERE doc_key = :k"),
            {"k": "docs/byfile"},
        )
        pid = _pid(session)
        policy = doc_privacy.policy_for(session, pid, Config.load())
        assert doc_privacy.closed_keys(session, pid, {"byfile", "docs/open"}, policy) == {"byfile"}
