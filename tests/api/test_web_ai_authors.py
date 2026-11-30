"""DEBT-028: веб-маршруты, пишущие текст модели, подписывают запись агентом.

До правки «Развернуть документ» и «Применить комментарии» писали автором
``ai:expand`` / ``ai:apply-comments``. Префикса ``ai`` нет в
``actor_kind_for_author``, поэтому запись падала в ветку legacy-формы и в
журнале выглядела правкой человека.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.infra.db import transactional
from cod_doc.infra.models.activity import ActivityEventModel
from cod_doc.infra.models.revisions import RevisionModel
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import comment_service as comments
from cod_doc.services import doc_service as docs
from tests.api.test_web_comments import _engine
from tests.api.test_web_comments import comments_client as _comments_client  # noqa: F401

if TYPE_CHECKING:
    from pathlib import Path

    import pytest
    from fastapi.testclient import TestClient

    from cod_doc.config import ProjectEntry


def _events(db_path: Path, kind: str) -> list[tuple[str | None, str]]:
    e, f = _engine(db_path)
    with transactional(f) as s:
        rows = s.execute(
            select(ActivityEventModel.actor_id, ActivityEventModel.actor_kind).where(
                ActivityEventModel.kind == kind
            )
        ).all()
    e.dispose()
    return [(a, k) for a, k in rows]


def _revision_authors(db_path: Path) -> set[str]:
    e, f = _engine(db_path)
    with transactional(f) as s:
        authors = set(s.execute(select(RevisionModel.author)).scalars())
    e.dispose()
    return authors


def test_expand_writes_agent_author(
    _comments_client: tuple[TestClient, ProjectEntry, Path],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, entry, db_path = _comments_client
    drafts = [
        SimpleNamespace(heading="Назначение", body="Тело раздела назначения."),
        SimpleNamespace(heading="Устройство", body="Тело раздела устройства."),
    ]
    monkeypatch.setattr("cod_doc.services.ai_text.expand_doc_sections", lambda *_a, **_k: drafts)

    r = client.post(f"/p/{entry.name}/docs/guides/intro/expand", data={"intent": ""})
    assert r.status_code == 200
    assert r.json()["created"] == len(drafts)

    added = [ev for ev in _events(db_path, "doc.section_added") if ev[0] != "human:test"]
    assert added == [("agent:expand", "agent")] * len(drafts)
    authors = _revision_authors(db_path)
    assert "agent:expand" in authors
    assert not any(a.startswith("ai:") for a in authors)


def test_apply_comments_writes_agent_author(
    _comments_client: tuple[TestClient, ProjectEntry, Path],  # noqa: F811
) -> None:
    client, entry, db_path = _comments_client
    client.post(
        f"/p/{entry.name}/docs/guides/intro/comments",
        data={"anchor": "overview", "body": "Переформулировать"},
    )
    e, f = _engine(db_path)
    with transactional(f) as s:
        proj_id = ProjectRepository(s).get_by_slug("demo").row_id
        doc = docs.get(s, proj_id, "guides/intro")
        cid = comments.list_for_document(s, doc.row_id, project_id=proj_id)[0].row_id
    e.dispose()

    r = client.post(
        f"/p/{entry.name}/docs/guides/intro/comments/apply/commit",
        data={
            "apply_anchor": "overview",
            "new_body__overview": "Новое тело раздела.",
            "comment_ids__overview": str(cid),
        },
        follow_redirects=False,
    )
    assert r.status_code == 303

    assert _events(db_path, "doc.section_updated") == [("agent:apply-comments", "agent")]
    authors = _revision_authors(db_path)
    assert "agent:apply-comments" in authors
    assert not any(a.startswith("ai:") for a in authors)
