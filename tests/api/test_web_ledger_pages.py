"""WUI-022/025: экраны проекта на ките Ledger — шапка `page_header`, одно пустое состояние."""

from __future__ import annotations

import re
from datetime import UTC, datetime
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
    from pathlib import Path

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
    "scenarios",
    "proposals",
    "commits",
    "metrics",
    "code-refs",
    "search",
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
    h1 = re.search(r'<h1 class="l-page-title[^"]*">(.*?)</h1>', r.text, re.DOTALL)
    assert h1 is not None
    assert not any(e in h1.group(1) for e in EMOJI), h1.group(1)
