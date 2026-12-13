"""REL-012: панель «Связи» (`_frag/relations.html`) на страницах сущностей."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update

from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import DocumentStatus, DocumentType
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import ADRModel, ScenarioModel
from cod_doc.services import doc_service
from tests.services.test_relation_service import W

if TYPE_CHECKING:
    from pathlib import Path

SLUG = "p"  # слаг проекта в `W`

#: (путь страницы, ref) — у «linked» есть ребро к story:US-007, у «lonely» нет ни одного.
LINKED = [
    (f"/p/{SLUG}/tasks/ADO-001", "task:ADO-001"),
    (f"/p/{SLUG}/stories/US-064", "story:US-064"),
    (f"/p/{SLUG}/docs/docs/a", "document:docs/a"),
    (f"/p/{SLUG}/adr/ADR-001", "adr:ADR-001"),
    (f"/p/{SLUG}/questions/Q-001", "question:Q-001"),
    (f"/p/{SLUG}/scenarios/SCN-001", "scenario:SCN-001"),
]
LONELY = [
    f"/p/{SLUG}/tasks/ADO-002",
    f"/p/{SLUG}/stories/US-100",
    f"/p/{SLUG}/docs/docs/b",
    f"/p/{SLUG}/adr/ADR-002",
    f"/p/{SLUG}/questions/Q-002",
    f"/p/{SLUG}/scenarios/SCN-002",
]


@pytest.fixture
def client(tmp_path: Path, migrate_db):  # type: ignore[no-untyped-def]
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

    engine = make_engine(f"sqlite:///{db_path}")
    with transactional(make_session_factory(engine)) as session:
        w = W(session, repo)
        w.question("Q-002")
        w.scenario("SCN-002")
        # `W` кладёт устаревший kind; страница сценария читает его как enum.
        session.execute(update(ScenarioModel).values(kind="happy_path"))
        for adr in ("ADR-001", "ADR-002"):
            session.add(ADRModel(project_id=w.pid, adr_id=adr, title=adr, uid=str(uuid.uuid4())))
        for key in ("docs/a", "docs/b"):
            doc_service.create(
                session,
                project_id=w.pid,
                doc_key=key,
                title=key,
                type=DocumentType.MODULE_SPEC,
                status=DocumentStatus.ACTIVE,
                owner="core",
                author="human:test",
            )
        session.flush()
        for _, ref in LINKED:
            w.relate(ref, "relates_to", "story:US-007", note="связано")
    engine.dispose()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


@pytest.mark.parametrize(("path", "ref"), LINKED)
def test_panel_lists_relations_grouped_with_badge(client, path: str, ref: str) -> None:  # type: ignore[no-untyped-def]
    r = client.get(path)
    assert r.status_code == 200
    assert 'id="relations"' in r.text
    # другой конец — одна и та же история; у самой US-007 он был бы US-064
    assert ">US-007<" in r.text
    assert f'href="/p/{SLUG}/stories/US-007"' in r.text
    # группа подписана по-человечески, код типа — в подсказке
    assert 'title="relates_to">Связано с' in r.text
    assert "l-tag-neutral" in r.text and ">история<" in r.text  # метка вида
    assert 'title="Источник: связь, записанная вручную"' in r.text
    assert "Добавить связь" in r.text


@pytest.mark.parametrize("path", LONELY)
def test_panel_without_relations_shows_empty_state_and_form(client, path: str) -> None:  # type: ignore[no-untyped-def]
    r = client.get(path)
    assert r.status_code == 200
    assert "Связей пока нет." in r.text
    assert f'href="/p/{SLUG}/stories/US-007"' not in r.text
    assert "Добавить связь" in r.text


def test_add_relation_form_writes_edge_and_redirects_back(client) -> None:  # type: ignore[no-untyped-def]
    r = client.post(
        f"/p/{SLUG}/relations",
        data={
            "from_ref": "story:US-100",
            "type": "depends_on",
            "to_ref": "story:US-064",
            "back": f"/p/{SLUG}/stories/US-100#relations",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == f"/p/{SLUG}/stories/US-100#relations"
    page = client.get(f"/p/{SLUG}/stories/US-100").text
    assert ">US-064<" in page
    assert 'title="depends_on">Зависит от' in page


def test_add_relation_reports_hint_and_rejects_foreign_back(client) -> None:  # type: ignore[no-untyped-def]
    bad = client.post(
        f"/p/{SLUG}/relations",
        data={
            "from_ref": "story:US-100",
            "type": "depend_on",
            "to_ref": "story:US-064",
            "back": f"/p/{SLUG}/stories/US-100",
        },
    )
    # Ошибка возвращает на страницу сущности: сообщение у формы, ввод сохранён.
    assert bad.status_code == 200
    assert bad.url.path == f"/p/{SLUG}/stories/US-100"
    assert "alert-error" in bad.text
    assert "Похоже: depends_on" in bad.text
    assert 'value="story:US-064"' in bad.text
    assert '<details class="q-add" open>' in bad.text
    evil = client.post(
        f"/p/{SLUG}/relations",
        data={
            "from_ref": "story:US-100",
            "type": "relates_to",
            "to_ref": "story:US-064",
            "back": "//evil.example/",
        },
        follow_redirects=False,
    )
    assert evil.status_code == 400


def test_sections_of_one_document_collapse_into_one_row(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """Упоминания в разделах одного документа — одна строка документа со списком разделов."""
    from types import SimpleNamespace

    from cod_doc.api.web import relations as rel

    monkeypatch.setattr(
        rel.doc_service, "get", lambda _s, _p, key: SimpleNamespace(title=f"Док {key}")
    )

    def row(ref: str, title: str) -> dict[str, object]:
        kind, _, key = ref.partition(":")
        return {"ref": ref, "kind": kind, "key": key, "title": title, "resolved": True}

    rows = [
        row("section:docs/a#1-one", "1. One"),
        row("adr:ADR-001", "Решение"),
        row("section:docs/a#2-two", "2. Two"),
        row("section:docs/b#x", "X"),
    ]
    out = rel._bundle_sections(None, 1, SLUG, rows)  # type: ignore[arg-type]
    assert [r["ref"] for r in out] == ["document:docs/a", "adr:ADR-001", "document:docs/b"]
    assert out[0]["title"] == "Док docs/a"
    assert out[0]["sections"] == [
        {"title": "1. One", "href": f"/p/{SLUG}/docs/docs/a#1-one"},
        {"title": "2. Two", "href": f"/p/{SLUG}/docs/docs/a#2-two"},
    ]


def test_url_row_key_is_host_without_credentials() -> None:
    """Ключ url-строки — хост: userinfo из старой строки в панель не попадает."""
    from cod_doc.api.web import relations as rel
    from cod_doc.services.relation_service import RelationView

    view = RelationView(
        label="relates_to",
        type="relates_to",
        other=None,
        other_ref="url:https://user:secret@example.com/x",
        other_title=None,
        direction="out",
        source="relation",
        resolved=True,
        note=None,
    )
    row = rel._row(SLUG, view)
    assert row["key"] == "example.com"
    assert row["title"] == "https://example.com/x"


def test_url_row_with_invalid_port_does_not_crash() -> None:
    """Порт-мусор в старой url-строке: `urlsplit().port` бросает ValueError — панель не падает."""
    from cod_doc.api.web import relations as rel
    from cod_doc.services.relation_service import RelationView

    view = RelationView(
        label="relates_to",
        type="relates_to",
        other=None,
        other_ref="url:https://example.com:abc/x",
        other_title=None,
        direction="out",
        source="relation",
        resolved=True,
        note=None,
    )
    row = rel._row(SLUG, view)
    assert row["key"] == "example.com"
    assert row["title"] == "https://example.com/x"
