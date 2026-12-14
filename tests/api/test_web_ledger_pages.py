"""WUI-022/025: экраны проекта на ките Ledger — шапка `page_header`, одно пустое состояние."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import Project as ProjectEntity
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.repositories import ProjectRepository

if TYPE_CHECKING:
    from collections.abc import Iterator

SLUG = "ledger-demo"

# WUI-022: экраны, чьи шапки переведены на ui.page_header.
PAGES = (
    "plans",
    "roadmap",
    "revisions",
    "costs",
    "docs/import",
    "docs/navigator",
    "routines",
    "run",
    "adr",
    "adr/shelves",
    "adr/graph",
    "scenarios",
    "proposals",
    "commits",
    "metrics",
    "code-refs",
    "search",
    # WUI-035: формы создания.
    "adr/new",
    "questions/new",
    "docs/new",
)
EMOJI = ("🏛️", "🗂️", "🧪", "🔗", "📊", "📎", "🔍")


@pytest.fixture
def client(tmp_path: Path, migrate_db) -> Iterator[TestClient]:  # type: ignore[no-untyped-def]
    repo = tmp_path / SLUG
    (repo / ".cod-doc").mkdir(parents=True)
    db_path = repo / ".cod-doc" / "state.db"
    migrate_db(db_path)
    entry = ProjectEntry(name=SLUG, path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)
    Project(entry).init()

    factory = make_session_factory(make_engine(f"sqlite:///{db_path}"))
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectRepository(session).add(
            ProjectEntity(slug=SLUG, title="Demo", root_path=str(repo), config={})
        )
        proj.created = now
        proj.updated = now

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


@pytest.mark.parametrize("page", PAGES)
def test_page_header_is_ledger_without_emoji(client: TestClient, page: str) -> None:
    r = client.get(f"/p/{SLUG}/{page}")
    assert r.status_code == 200, r.text[:500]
    assert 'class="l-page-header"' in r.text
    # Как на остальных экранах Ledger: сначала вкладки проекта, потом шапка.
    assert r.text.index('<nav class="tabs') < r.text.index('class="l-page-header"')
    h1 = re.search(r'<h1 class="l-page-title[^"]*">(.*?)</h1>', r.text, re.DOTALL)
    assert h1 is not None
    assert not any(e in h1.group(1) for e in EMOJI), h1.group(1)


def test_templates_use_only_the_kit_empty_state() -> None:
    """WUI-025: пустое состояние — только ui.empty (.l-empty)."""
    root = Path(__file__).resolve().parents[2] / "cod_doc" / "templates" / "web"
    legacy = re.compile(r"\b(tasks-empty|routine-empty|gen-empty|ds-empty-body)\b")
    hits = [
        f"{tpl.relative_to(root)}: {m.group(1)}"
        for tpl in root.rglob("*.html")
        for m in legacy.finditer(tpl.read_text(encoding="utf-8"))
    ]
    assert not hits, hits


def _legacy_class_hits(cls: str) -> list[str]:
    """Вхождения класса `cls` в шаблонах и CSS; `l-page-header` кита не в счёт."""
    root = Path(__file__).resolve().parents[2] / "cod_doc"
    pattern = re.compile(rf"(?<![\w-]){re.escape(cls)}")
    return [
        f"{f.relative_to(root)}:{n}"
        for f in [*(root / "templates").rglob("*.html"), *(root / "static").rglob("*.css")]
        for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1)
        if pattern.search(line)
    ]


def test_legacy_page_header_is_gone() -> None:
    """WUI-035: шапка экрана — только ui.page_header; `.page-header` не возвращается."""
    assert not _legacy_class_hits("page-header")


def test_legacy_filter_bar_is_gone() -> None:
    """WUI-036: фильтры — поля и чипы кита; `.filter-bar` не возвращается."""
    assert not _legacy_class_hits("filter-bar")
