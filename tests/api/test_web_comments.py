"""Comments — section-bubbles + doc-level zone CRUD; «Применить комментарии» — ход ассистента."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from cod_doc.api.web.assist_ui import assist_ui_invalidate
from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import (
    AssistAccessLevel,
    DocumentStatus,
    DocumentType,
    Sensitivity,
    saved_row_id,
)
from cod_doc.domain.entities import Project as ProjectEntity
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import comment_service as comments
from cod_doc.services import doc_service as docs
from cod_doc.services.assist_service import policy
from cod_doc.services.project_lookup import require_project_id
from tests._assist_mcp import LOCAL, assist_demo, with_db  # noqa: F401
from tests._scope import only_project_id

if TYPE_CHECKING:
    from cod_doc.domain.ids import ProjectId


@pytest.fixture
def comments_client(tmp_path: Path, migrate_db):
    repo = tmp_path / "demo-repo"
    (repo / ".cod-doc").mkdir(parents=True)
    db_path = repo / ".cod-doc" / "state.db"
    migrate_db(db_path)

    entry = ProjectEntry(name="demo", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()

    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectRepository(session).add(
            ProjectEntity(slug="demo", title="Demo", root_path=str(repo), config={})
        )
        proj.created = now
        proj.updated = now
        session.flush()
        doc = docs.create(
            session,
            project_id=saved_row_id(proj),
            doc_key="guides/intro",
            type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE,
            title="Intro",
            author="human:test",
            owner="human:test",
            sensitivity=Sensitivity.INTERNAL,
            preamble="Intro preamble.",
        )
        docs.add_section(
            session,
            project_id=only_project_id(session),
            document_id=saved_row_id(doc),
            anchor="overview",
            heading="Overview",
            level=2,
            position=0,
            body="Body of overview.",
            author="human:test",
        )
    engine.dispose()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield client, entry, db_path


def _engine(db_path):
    e = make_engine(f"sqlite:///{db_path}")
    f = make_session_factory(e)
    return e, f


def test_create_section_comment_via_post(comments_client) -> None:
    client, entry, db_path = comments_client
    r = client.post(
        f"/p/{entry.name}/docs/guides/intro/comments",
        data={"anchor": "overview", "body": "Add a code example", "quote": "Body of overview."},
        follow_redirects=False,
    )
    assert r.status_code == 303
    # Section comments redirect back to the section anchor so the
    # viewport stays put; doc-level ones go to #comments (see other test).
    assert r.headers["location"].endswith("#overview")

    e, f = _engine(db_path)
    with transactional(f) as s:
        # Project + doc lookup via service.
        proj_id = require_project_id(s, "demo")
        doc = docs.get(s, proj_id, "guides/intro")
        assert doc is not None
        rows = comments.list_for_document(s, saved_row_id(doc), project_id=proj_id)
    e.dispose()
    assert len(rows) == 1
    assert rows[0].anchor == "overview"
    assert rows[0].body == "Add a code example"
    assert rows[0].quote == "Body of overview."
    assert rows[0].status == "open"


def test_create_doc_level_comment(comments_client) -> None:
    client, entry, db_path = comments_client
    r = client.post(
        f"/p/{entry.name}/docs/guides/intro/comments",
        data={"body": "Document needs a glossary"},
        follow_redirects=False,
    )
    assert r.status_code == 303

    e, f = _engine(db_path)
    with transactional(f) as s:
        proj_id = require_project_id(s, "demo")
        doc = docs.get(s, proj_id, "guides/intro")
        assert doc is not None
        rows = comments.list_for_document(s, saved_row_id(doc), project_id=proj_id)
    e.dispose()
    assert len(rows) == 1
    assert rows[0].section_id is None
    assert rows[0].anchor is None
    assert rows[0].body == "Document needs a glossary"


def test_comment_resolve_and_reopen(comments_client) -> None:
    client, entry, db_path = comments_client
    client.post(
        f"/p/{entry.name}/docs/guides/intro/comments",
        data={"anchor": "overview", "body": "Tighten this"},
        follow_redirects=False,
    )

    e, f = _engine(db_path)
    with transactional(f) as s:
        proj_id = require_project_id(s, "demo")
        doc = docs.get(s, proj_id, "guides/intro")
        assert doc is not None
        cid = comments.list_for_document(s, saved_row_id(doc), project_id=proj_id)[0].row_id
    e.dispose()

    r = client.post(
        f"/p/{entry.name}/docs/guides/intro/comments/{cid}/resolve",
        follow_redirects=False,
    )
    assert r.status_code == 303

    e, f = _engine(db_path)
    with transactional(f) as s:
        c = comments.get(s, cid, project_id=proj_id)
        assert c is not None
    e.dispose()
    assert c.status == "resolved"

    r = client.post(
        f"/p/{entry.name}/docs/guides/intro/comments/{cid}/reopen",
        follow_redirects=False,
    )
    assert r.status_code == 303
    e, f = _engine(db_path)
    with transactional(f) as s:
        c = comments.get(s, cid, project_id=proj_id)
        assert c is not None
    e.dispose()
    assert c.status == "open"


def test_comment_delete(comments_client) -> None:
    client, entry, db_path = comments_client
    client.post(
        f"/p/{entry.name}/docs/guides/intro/comments",
        data={"body": "Doc-level note"},
        follow_redirects=False,
    )
    e, f = _engine(db_path)
    with transactional(f) as s:
        proj_id = require_project_id(s, "demo")
        doc = docs.get(s, proj_id, "guides/intro")
        assert doc is not None
        cid = comments.list_for_document(s, saved_row_id(doc), project_id=proj_id)[0].row_id
    e.dispose()

    r = client.post(
        f"/p/{entry.name}/docs/guides/intro/comments/{cid}/delete",
        follow_redirects=False,
    )
    assert r.status_code == 303
    e, f = _engine(db_path)
    with transactional(f) as s:
        assert comments.get(s, cid, project_id=proj_id) is None
    e.dispose()


def test_doc_show_renders_comment_badge_and_doclevel_zone(comments_client) -> None:
    client, entry, _ = comments_client
    # Seed one section comment + one doc-level.
    client.post(
        f"/p/{entry.name}/docs/guides/intro/comments",
        data={"anchor": "overview", "body": "Improve this section"},
    )
    client.post(
        f"/p/{entry.name}/docs/guides/intro/comments",
        data={"body": "Add references section at the end"},
    )
    r = client.get(f"/p/{entry.name}/docs/guides/intro")
    assert r.status_code == 200
    html = r.text
    # Section bubble
    assert "Improve this section" in html
    assert 'class="section-comments"' in html
    # Doc-level zone
    assert "Add references section at the end" in html
    assert "ds-comment-doclevel-list" in html
    # Counter chip
    assert "open" in html


def test_comments_json_returns_all(comments_client) -> None:
    client, entry, _ = comments_client
    client.post(
        f"/p/{entry.name}/docs/guides/intro/comments",
        data={"anchor": "overview", "body": "First"},
    )
    client.post(
        f"/p/{entry.name}/docs/guides/intro/comments",
        data={"body": "Second"},
    )
    r = client.get(f"/p/{entry.name}/docs/guides/intro/comments.json")
    assert r.status_code == 200
    rows = r.json()
    assert len(rows) == 2
    assert {row["body"] for row in rows} == {"First", "Second"}


_PKG = Path(__file__).resolve().parents[2] / "cod_doc"


def test_apply_routes_are_gone(comments_client) -> None:
    """ASI-063: прямой записи «Применить комментарии» нет — только ход ассистента."""
    client, entry, db_path = comments_client
    client.post(
        f"/p/{entry.name}/docs/guides/intro/comments",
        data={"anchor": "overview", "body": "Reword this"},
    )
    base = f"/p/{entry.name}/docs/guides/intro/comments/apply"
    assert client.post(base).status_code in (404, 405)
    r = client.post(
        f"{base}/commit",
        data={"apply_anchor": "overview", "new_body__overview": "Чужое тело.",
              "comment_ids__overview": "1"},
    )  # fmt: skip
    assert r.status_code in (404, 405)

    e, f = _engine(db_path)
    with transactional(f) as s:
        proj_id = require_project_id(s, "demo")
        doc = docs.get(s, proj_id, "guides/intro")
        assert doc is not None
        body = docs.get_sections(s, saved_row_id(doc), project_id=proj_id)[0].body
        statuses = [
            c.status for c in comments.list_for_document(s, saved_row_id(doc), project_id=proj_id)
        ]
    e.dispose()
    assert body == "Body of overview."
    assert statuses == ["open"]
    assert not (_PKG / "templates" / "web" / "_frag" / "comment_apply_preview.html").exists()
    hits = [
        p.relative_to(_PKG).as_posix()
        for p in _PKG.rglob("*")
        if p.is_file() and p.suffix in {".py", ".html", ".js", ".md"}
        for literal in ("ai:apply-comments", "agent:apply-comments")
        if literal in p.read_text(encoding="utf-8")
    ]
    assert hits == []


def test_comments_block_offers_assist_action(assist_demo: None) -> None:  # noqa: F811
    from cod_doc.api.server import app

    def corpus(s: Any, pid: ProjectId) -> None:
        doc = docs.create(
            s, project_id=pid, doc_key="guide", type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE, title="Guide", author="human:a", owner="human:a",
        )  # fmt: skip
        docs.add_section(
            s, project_id=pid, document_id=saved_row_id(doc), anchor="formats", heading="Форматы",
            level=2, position=0, body="CSV.", author="human:a",
        )  # fmt: skip
        comments.create(s, project_id=pid, document_id=saved_row_id(doc), body="Добавить JSON",
                        anchor="formats")  # fmt: skip

    with_db(corpus)
    with_db(
        lambda s, pid: policy.policy_set(
            s, pid, caller=LOCAL, access_level=AssistAccessLevel.DRAFT, cfg=Config.load()
        )
    )
    assist_ui_invalidate("demo")
    with TestClient(app, follow_redirects=False) as client:
        page = client.get("/p/demo/docs/guide").text
    start = page.index('id="comments"')
    block = page[start : page.index("</section>", start)]
    form = block[block.rindex("<form", 0, block.index('id="assist-apply-comments"')) :]
    form = form[: form.index("</form>")]
    assert 'action="/p/demo/assist/turn"' in form
    for name, value in (("kind", "document"), ("ref", "guide"), ("mode", "generate"),
                        ("action", "apply_comments")):  # fmt: skip
        assert f'name="{name}" value="{value}"' in form, name
    assert "Применить комментарии" in form
    assert "/comments/apply" not in page
