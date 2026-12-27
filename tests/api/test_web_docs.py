"""WEB-003: docs list + show through DocService over the embedded sqlite DB."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from cod_doc.api import deps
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
from cod_doc.domain.entities import (
    Project as ProjectEntity,
)
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import doc_service as docs
from cod_doc.services.assist_service import policy
from tests._assist_mcp import (  # noqa: F401
    LOCAL,
    assist_demo,
    close_session,
    open_session,
    with_db,
)
from tests._scope import only_project_id

if TYPE_CHECKING:
    from cod_doc.domain.ids import ProjectId


@pytest.fixture
def docs_client(tmp_path: Path, migrate_db):
    """Project with `.cod-doc/state.db` migrated and seeded."""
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

    # Seed: ProjectModel with matching slug + one document with two sections.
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
            doc_key="modules/M1-auth/overview",
            type=DocumentType.MODULE_SPEC,
            status=DocumentStatus.ACTIVE,
            title="Auth Module Overview",
            author="human:dakh",
            owner="human:dakh",
            sensitivity=Sensitivity.INTERNAL,
            preamble="Top preamble.",
        )
        docs.add_section(
            session,
            project_id=only_project_id(session),
            document_id=saved_row_id(doc),
            anchor="data-model",
            heading="Data Model",
            level=2,
            position=0,
            body="Entities and tables.",
            author="human:dakh",
        )
        docs.add_section(
            session,
            project_id=only_project_id(session),
            document_id=saved_row_id(doc),
            anchor="api",
            heading="API",
            level=2,
            position=1,
            body="Endpoints.",
            author="human:dakh",
        )
    engine.dispose()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield client, entry


def test_docs_list_renders_seeded_doc(docs_client) -> None:
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs")
    assert r.status_code == 200
    assert "modules/M1-auth/overview" in r.text
    assert "Auth Module Overview" in r.text
    assert "module-spec" in r.text
    assert "active" in r.text
    # Tab strip: Docs is the active one
    assert 'class="active" href="/p/demo/docs"' in r.text


def test_docs_list_warns_when_db_absent(tmp_path: Path) -> None:
    """No `.cod-doc/state.db` → page renders with a 'not initialized' notice."""
    repo = tmp_path / "no-db"
    repo.mkdir()
    entry = ProjectEntry(name="bare", path=str(repo))

    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get(f"/p/{entry.name}/docs")
    assert r.status_code == 200
    assert "DB-проект не инициализирован" in r.text


def test_doc_show_renders_sections_and_body(docs_client) -> None:
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs/modules/M1-auth/overview")
    assert r.status_code == 200
    assert "Auth Module Overview" in r.text
    # sections nav
    assert 'href="#data-model"' in r.text
    assert 'href="#api"' in r.text
    assert "Data Model" in r.text
    # body via document_body view: preamble + section bodies
    assert "Top preamble." in r.text
    assert "Entities and tables." in r.text
    assert "Endpoints." in r.text


def test_doc_show_404_when_doc_missing(docs_client) -> None:
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs/no/such/doc")
    assert r.status_code == 404


def test_doc_show_404_when_db_absent(tmp_path: Path) -> None:
    repo = tmp_path / "no-db2"
    repo.mkdir()
    entry = ProjectEntry(name="bare2", path=str(repo))

    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get(f"/p/{entry.name}/docs/anything")
    assert r.status_code == 404


# ── COD-078: redesigned docs page ──────────────────────────────────────


def test_docs_list_renders_the_section_rail_by_default(docs_client) -> None:
    """ADO-116: по умолчанию корпус делится разделами дерева, а не каталогами.

    До этого экран показывал вложенные ``<details>`` по компонентам
    ``doc_key``, то есть зеркало файловой кучи: на живом корпусе — 14 папок
    `cod_doc/skills/*` с одним файлом внутри каждой.
    """
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs")
    body = r.text
    # Toolbar with three create actions and an import section.
    assert "New blank" in body
    assert "Generate via AI" in body
    assert "Import markdown" in body
    # Filter bar
    assert 'name="q"' in body
    # Рельс на месте, и в нём есть вход «все документы».
    assert 'class="docs-rail"' in body
    assert "Все документы" in body
    # Документ показан человеческим заголовком, ключ — второй строкой.
    assert "Auth Module Overview" in body
    assert "modules/M1-auth/overview" in body
    # Counts row
    assert "active" in body and "draft" in body


def test_docs_list_group_by_path_still_offers_folders(docs_client) -> None:
    """Группировка по каталогу осталась — как одно из измерений, не как режим."""
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs?group=path")
    assert r.status_code == 200
    assert 'class="docs-rail"' in r.text
    assert "modules" in r.text


def test_docs_list_filter_form_carries_group_and_node(docs_client) -> None:
    """Регрессия: «Применить» не должен сбрасывать вид.

    До ADO-116 форма фильтра не несла ``view``, поэтому применение фильтра в
    плоском режиме молча возвращало в дерево.
    """
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs?group=type&node=module-spec")
    body = r.text
    assert '<input type="hidden" name="group" value="type">' in body
    assert '<input type="hidden" name="node" value="module-spec">' in body


def test_docs_list_shows_unplaced_counter(docs_client) -> None:
    """Инбокс виден числом: пока он не пуст, корпус не разложен."""
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs")
    assert "Не разложено" in r.text


def test_docs_list_search_filter_drops_non_matches(docs_client) -> None:
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs?q=auth")
    assert r.status_code == 200
    assert "modules/M1-auth/overview" in r.text

    r2 = client.get(f"/p/{entry.name}/docs?q=does-not-exist")
    assert r2.status_code == 200
    assert "Под фильтр ничего не попало" in r2.text


def test_docs_list_status_filter_only_active(docs_client) -> None:
    client, entry = docs_client
    # Seed an extra DRAFT doc so the filter has something to remove.
    db_path = entry.cod_doc_dir / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        proj = ProjectRepository(session).get_by_slug(entry.name)
        assert proj is not None
        docs.create(
            session,
            project_id=saved_row_id(proj),
            doc_key="drafts/extra",
            type=DocumentType.MODULE_SPEC,
            status=DocumentStatus.DRAFT,
            title="Extra",
            author="human:dakh",
            owner="human:dakh",
            sensitivity=Sensitivity.INTERNAL,
        )
    engine.dispose()

    r = client.get(f"/p/{entry.name}/docs?status=active")
    assert "modules/M1-auth/overview" in r.text
    assert "drafts/extra" not in r.text


def test_doc_new_form_renders(docs_client) -> None:
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs/new")
    assert r.status_code == 200
    assert 'name="doc_key"' in r.text
    assert 'name="preamble"' in r.text


def test_doc_new_creates_and_redirects(docs_client) -> None:
    client, entry = docs_client
    r = client.post(
        f"/p/{entry.name}/docs/new",
        data={
            "doc_key": "guides/onboarding",
            "title": "Onboarding",
            "type": "guide",
            "status": "draft",
            "sensitivity": "internal",
            "owner": "human:dakh",
            "preamble": "Welcome.",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"].endswith("/docs/guides/onboarding")

    follow = client.get(f"/p/{entry.name}/docs/guides/onboarding")
    assert "Onboarding" in follow.text


def test_doc_new_rejects_duplicate_key(docs_client) -> None:
    client, entry = docs_client
    r = client.post(
        f"/p/{entry.name}/docs/new",
        data={
            "doc_key": "modules/M1-auth/overview",  # already seeded
            "title": "Dup",
            "type": "module-spec",
            "status": "draft",
            "sensitivity": "internal",
            "owner": "",
            "preamble": "",
        },
        follow_redirects=False,
    )
    assert r.status_code in (303, 422)
    if r.status_code == 303:
        # Falls back to flash-cookie error redirect — location may be
        # the Referer or "/" when no Referer is set in the test client.
        assert r.cookies.get("flash_message")


def test_doc_generate_form_lists_sources(docs_client) -> None:
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs/generate")
    body = r.text
    assert "Generate document via AI" in body
    assert "modules/M1-auth/overview" in body
    assert 'name="source"' in body
    assert 'name="intent"' in body


def test_doc_generate_preview_then_save(docs_client, monkeypatch) -> None:
    """Mock ai_generate.generate_doc_from_sources, run through preview→save."""
    client, entry = docs_client
    from cod_doc.services import ai_generate

    def fake(sources, *, cfg, intent="", target_type="module-spec"):
        return ai_generate.DocDraft(
            doc_key="guides/derived",
            title="Derived guide",
            type="guide",
            preamble="Derived from sources.",
            sections=[
                ("Overview", "## Overview body"),
                ("Steps", "1. step\n2. step"),
            ],
            sources=[k for k, _ in sources],
        ), ai_generate.GenerationMeta(
            model="test/m", input_tokens=10, output_tokens=20, duration_ms=5
        )

    monkeypatch.setattr(ai_generate, "generate_doc_from_sources", fake)

    preview = client.post(
        f"/p/{entry.name}/docs/generate",
        data={
            "source": "modules/M1-auth/overview",
            "type": "guide",
            "intent": "make a quickstart",
        },
        headers={"HX-Request": "true"},
    )
    assert preview.status_code == 200
    body = preview.text
    assert "Derived guide" in body
    assert "Overview" in body
    assert 'name="section_heading"' in body
    assert 'name="section_body"' in body

    save = client.post(
        f"/p/{entry.name}/docs/generate/save",
        data={
            "doc_key": "guides/derived",
            "title": "Derived guide",
            "type": "guide",
            "preamble": "Derived from sources.",
            "section_heading": ["Overview", "Steps"],
            "section_body": ["body", "1. one"],
            "source": ["modules/M1-auth/overview"],
        },
        follow_redirects=False,
    )
    assert save.status_code == 303
    follow = client.get(f"/p/{entry.name}/docs/guides/derived")
    assert "Derived guide" in follow.text
    assert "Overview" in follow.text


def test_doc_generate_preview_handles_ai_error(docs_client, monkeypatch) -> None:
    client, entry = docs_client
    from cod_doc.services import ai_generate
    from cod_doc.services.ai_text import AIBackendError

    monkeypatch.setattr(
        ai_generate,
        "generate_doc_from_sources",
        lambda *a, **kw: (_ for _ in ()).throw(AIBackendError("budget exceeded")),
    )
    r = client.post(
        f"/p/{entry.name}/docs/generate",
        data={
            "source": "modules/M1-auth/overview",
            "type": "guide",
            "intent": "x",
        },
        headers={"HX-Request": "true"},
    )
    assert r.status_code == 200
    assert "AI error: budget exceeded" in r.text


def test_doc_show_links_panel_renders(docs_client) -> None:
    """Outgoing/incoming sections render even with zero links seeded."""
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs/modules/M1-auth/overview")
    body = r.text
    assert "Outgoing" in body
    assert "Incoming" in body
    assert "No outgoing links yet" in body or "Nobody links here yet" in body


# ── COD-052: doc accept flow ────────────────────────────────────────────


def test_doc_show_renders_accept_button_when_draft(docs_client) -> None:
    """Draft docs surface an 'Accept' button; active docs do not."""
    client, entry = docs_client
    # Seed a DRAFT doc.
    db_path = entry.cod_doc_dir / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        proj = ProjectRepository(session).get_by_slug(entry.name)
        assert proj is not None
        docs.create(
            session,
            project_id=saved_row_id(proj),
            doc_key="drafts/spec",
            type=DocumentType.MODULE_SPEC,
            status=DocumentStatus.DRAFT,
            title="Draft spec",
            author="human:dakh",
            owner="human:dakh",
            sensitivity=Sensitivity.INTERNAL,
        )
    engine.dispose()

    r = client.get(f"/p/{entry.name}/docs/drafts/spec")
    assert "Accept" in r.text and "active" in r.text
    assert f"/p/{entry.name}/docs-accept" in r.text

    # ACTIVE doc seeded by fixture should NOT have the button.
    r2 = client.get(f"/p/{entry.name}/docs/modules/M1-auth/overview")
    assert "Accept (status → active)" not in r2.text


def test_doc_accept_endpoint_promotes_status(docs_client) -> None:
    client, entry = docs_client
    db_path = entry.cod_doc_dir / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        proj = ProjectRepository(session).get_by_slug(entry.name)
        assert proj is not None
        docs.create(
            session,
            project_id=saved_row_id(proj),
            doc_key="drafts/another",
            type=DocumentType.MODULE_SPEC,
            status=DocumentStatus.DRAFT,
            title="Another",
            author="human:dakh",
            owner="human:dakh",
            sensitivity=Sensitivity.INTERNAL,
        )
    engine.dispose()

    r = client.post(
        f"/p/{entry.name}/docs-accept",
        data={"doc_key": "drafts/another"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"].endswith("/docs/drafts/another")

    # The doc now reports ACTIVE on its detail page.
    follow = client.get(f"/p/{entry.name}/docs/drafts/another")
    assert "active" in follow.text


def test_doc_accept_endpoint_400_on_missing_doc_key(docs_client) -> None:
    client, entry = docs_client
    r = client.post(f"/p/{entry.name}/docs-accept", data={})
    assert r.status_code == 400


def test_doc_accept_endpoint_404_on_unknown_doc(docs_client) -> None:
    client, entry = docs_client
    r = client.post(
        f"/p/{entry.name}/docs-accept",
        data={"doc_key": "ghost"},
        follow_redirects=False,
    )
    assert r.status_code == 404


def _add_doc(entry, doc_key: str, status: DocumentStatus) -> None:
    """Дописать документ в БД проекта из фикстуры."""
    from pathlib import Path as _Path

    from cod_doc.infra.models import ProjectModel

    db_path = _Path(entry.path) / ".cod-doc" / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        proj = session.query(ProjectModel).filter(ProjectModel.slug == entry.name).one()
        docs.create(
            session,
            project_id=proj.row_id,
            doc_key=doc_key,
            type=DocumentType.GUIDE,
            status=status,
            title=doc_key,
            author="human:test",
            owner="human:test",
            sensitivity=Sensitivity.INTERNAL,
            preamble="x",
        )
    engine.dispose()


def _rail_total(body: str) -> int:
    """Счётчик у пункта «Все документы»."""
    import re

    m = re.search(r"Все документы</span>\s*<span class=\"docs-rail-count\">(\d+)</span>", body)
    assert m, "пункт «Все документы» не найден в рельсе"
    return int(m.group(1))


def test_rail_total_counts_what_the_table_shows(docs_client) -> None:
    """«Все документы» — такой же пункт рельса и живёт по тому же фильтру.

    Он брал корпусный `stats.total`, а остальные пункты — отфильтрованный
    корпус. На живом проекте это выглядело как «170» над суммой каталогов
    в 169: один спрятанный deprecated-документ. Счётчик обещал строку,
    которой в таблице нет.
    """
    client, entry = docs_client
    _add_doc(entry, "legacy/old", DocumentStatus.DEPRECATED)

    body = client.get(f"/p/{entry.name}/docs").text
    rows = body.count('class="docs-cell-title"')

    assert rows, "таблица пуста — тест ничего не проверяет"
    assert _rail_total(body) == rows


def test_rail_total_follows_the_status_tab(docs_client) -> None:
    """Обратная сторона: на вкладке «All» скрытый документ возвращается в счёт."""
    client, entry = docs_client
    _add_doc(entry, "legacy/old", DocumentStatus.DEPRECATED)

    live = client.get(f"/p/{entry.name}/docs").text
    everything = client.get(f"/p/{entry.name}/docs?status=all").text

    assert _rail_total(everything) == _rail_total(live) + 1


def _crumbs(body: str) -> str:
    """Фрагмент навигационной цепочки — отдельно от ссылок рельса и таблицы."""
    import re

    m = re.search(r'<nav class="crumbs">(.*?)</nav>', body, re.S)
    assert m, "крошки не найдены на странице"
    return m.group(1)


def _seed_doc_tree(entry, doc_key: str = "modules/M1-auth/overview") -> None:
    """Раздел «modules» с ребёнком «modules-m1»; документ привязан к ребёнку."""
    from cod_doc.services import doc_tree_service as doc_tree

    db_path = entry.cod_doc_dir / "state.db"
    engine = make_engine(f"sqlite:///{db_path}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        proj = ProjectRepository(session).get_by_slug(entry.name)
        assert proj is not None
        doc_tree.create_node(
            session,
            project_id=saved_row_id(proj),
            node_key="modules",
            title="Modules",
            author="human:test",
        )
        doc_tree.create_node(
            session,
            project_id=saved_row_id(proj),
            node_key="modules-m1",
            title="M1 Auth",
            author="human:test",
            parent_key="modules",
        )
        doc_tree.assign(
            session,
            project_id=saved_row_id(proj),
            doc_key=doc_key,
            node_key="modules-m1",
            author="human:test",
        )
    engine.dispose()


def test_docs_list_crumbs_show_selected_node_chain(docs_client) -> None:
    """При `?group=node&node=…` крошки показывают путь от корня дерева."""
    client, entry = docs_client
    _seed_doc_tree(entry)

    crumbs = _crumbs(client.get(f"/p/{entry.name}/docs?group=node&node=modules-m1").text)

    assert '/p/demo/docs?group=node&amp;node=modules">Modules</a>' in crumbs
    assert "<span>M1 Auth</span>" in crumbs


def test_docs_list_crumbs_without_selection_stay_flat(docs_client) -> None:
    """Без выбранного пункта рельса крошки — прежние: «… / Docs»."""
    client, entry = docs_client
    _seed_doc_tree(entry)

    crumbs = _crumbs(client.get(f"/p/{entry.name}/docs").text)

    assert "<span>Docs</span>" in crumbs
    assert "node=" not in crumbs


def test_doc_show_crumbs_include_doc_node(docs_client) -> None:
    """Страница документа показывает его раздел между Docs и doc_key."""
    client, entry = docs_client
    _seed_doc_tree(entry)

    crumbs = _crumbs(client.get(f"/p/{entry.name}/docs/modules/M1-auth/overview").text)

    assert '/p/demo/docs?group=node&amp;node=modules">Modules</a>' in crumbs
    assert '/p/demo/docs?group=node&amp;node=modules-m1">M1 Auth</a>' in crumbs
    assert "<span>modules/M1-auth/overview</span>" in crumbs


def test_doc_show_crumbs_without_node_stay_flat(docs_client) -> None:
    """Документ без раздела (Инбокс) — крошки как раньше, без лишнего сегмента."""
    client, entry = docs_client

    crumbs = _crumbs(client.get(f"/p/{entry.name}/docs/modules/M1-auth/overview").text)

    assert "node=" not in crumbs
    assert "<span>modules/M1-auth/overview</span>" in crumbs


def test_docs_list_crumbs_unknown_node_stay_flat(docs_client) -> None:
    """Устаревшая ссылка на несуществующий раздел — плоские крошки, не 500."""
    client, entry = docs_client

    r = client.get(f"/p/{entry.name}/docs?group=node&node=bogus")

    assert r.status_code == 200
    crumbs = _crumbs(r.text)
    assert "<span>Docs</span>" in crumbs
    assert "node=" not in crumbs


# ── WUI-002: документ в шторке — только чтение ──────────────────────────


_DOC_URL = "/p/demo/docs/modules/M1-auth/overview"


def test_doc_peek_returns_read_only_fragment(docs_client) -> None:
    client, _entry = docs_client
    r = client.get(f"{_DOC_URL}?peek=1", headers={"HX-Request": "true"})
    assert r.status_code == 200
    body = r.text
    assert body.lstrip().startswith("<article")
    assert 'data-peek-kind="doc"' in body
    assert f'data-peek-url="{_DOC_URL}"' in body
    assert 'data-peek-title="Auth Module Overview"' in body
    # Тело и оглавление на месте. id секций с префиксом peek-: шторка может
    # лежать поверх страницы того же документа, а два id="api" в одном DOM
    # делают #api неоднозначным. Оглавление ведёт на префиксные id.
    assert "Entities and tables." in body
    assert 'id="peek-data-model"' in body
    assert 'id="peek-section-api"' in body
    assert 'href="#peek-api"' in body
    assert 'id="data-model"' not in body
    assert 'id="section-api"' not in body
    # Только чтение: ни правки, ни комментариев, ни служебных панелей страницы.
    for page_only in (
        "<html",
        'class="crumbs"',
        "<script",
        "section-edit-btn",
        "section-comment-btn",
        'id="comments"',
        'id="doc-suggestions"',
        'id="doc-links"',
        'id="doc-body"',
        'id="comment-modal"',
        "?raw=1",
        "docs-accept",
    ):
        assert page_only not in body, page_only


def _seed_doc(entry, doc_key: str, preamble: str) -> None:
    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        proj = ProjectRepository(session).get_by_slug(entry.name)
        assert proj is not None
        docs.create(
            session,
            project_id=saved_row_id(proj),
            doc_key=doc_key,
            type=DocumentType.MODULE_SPEC,
            status=DocumentStatus.ACTIVE,
            title="Preamble probe",
            author="human:dakh",
            owner="human:dakh",
            sensitivity=Sensitivity.INTERNAL,
            preamble=preamble,
        )
    engine.dispose()


def _preamble_card(body: str) -> str:
    """Открывающий тег `<details>` карточки preamble."""
    marker = body.index("data-doc-preamble")
    start = body.rindex("<details", 0, marker)
    return body[start : body.index(">", marker) + 1]


def test_doc_preamble_is_a_card_open_when_short(docs_client) -> None:
    """ADO-113: короткий preamble — открытая карточка со сводкой «N строк»."""
    client, _entry = docs_client
    body = client.get(_DOC_URL).text
    assert "Preamble · 1 строка" in body
    card = _preamble_card(body)
    assert 'class="l-group' in card
    assert " open" in card
    assert "Top preamble." in body


def test_doc_preamble_long_is_collapsed(docs_client) -> None:
    """ADO-113: preamble длиннее 600 знаков — свёрнутый `<details>`, не простыня."""
    client, entry = docs_client
    _seed_doc(entry, "long/pre", "\n".join(f"Строка преамбулы номер {i}." for i in range(40)))
    body = client.get(f"/p/{entry.name}/docs/long/pre").text
    assert "Preamble · 40 строк" in body
    card = _preamble_card(body)
    assert " open" not in card
    assert "Строка преамбулы номер 39." in body


def test_doc_page_uses_ledger_kit(docs_client) -> None:
    client, _entry = docs_client
    body = client.get(_DOC_URL).text
    assert 'class="l-page-title' in body
    assert "l-group" in body
    assert "doc · module-spec" in body
    assert "l-tag-ok" in body  # статус active — метка кита


def test_doc_peek_renders_the_kit_card_without_script(docs_client) -> None:
    client, _entry = docs_client
    body = client.get(f"{_DOC_URL}?peek=1", headers={"HX-Request": "true"}).text
    assert 'class="l-page-title' in body
    assert "data-doc-preamble" in body
    assert "<script" not in body


def test_doc_links_are_groups_with_counts(docs_client) -> None:
    client, _entry = docs_client
    body = client.get(_DOC_URL).text
    for title in ("Outgoing", "Incoming"):
        assert f'<span class="l-group-title" title="{title}">{title}</span>' in body
    assert body.count('<span class="l-group-count" data-filter-count>0</span>') >= 2


def test_doc_peek_ignores_raw_mode(docs_client) -> None:
    """Сырой режим — переключатель страницы; шторка всегда отрисованная."""
    client, _entry = docs_client
    body = client.get(f"{_DOC_URL}?peek=1&raw=1", headers={"HX-Request": "true"}).text
    assert 'data-peek-kind="doc"' in body
    assert '<pre class="md-preview">' not in body
    assert "Entities and tables." in body


def test_doc_peek_unknown_doc_is_html_404(docs_client) -> None:
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs/no/such/doc?peek=1")
    assert r.status_code == 404
    assert "peek-error" in r.text
    assert 'href="/p/demo/docs/no/such/doc" data-no-peek' in r.text


def test_doc_page_keeps_editing_and_comments(docs_client) -> None:
    """Полная страница не потеряла ничего из того, что шторка выключает."""
    client, _entry = docs_client
    body = client.get(_DOC_URL).text
    for page_part in (
        'class="crumbs"',
        "section-edit-btn",
        "section-comment-btn",
        'id="comments"',
        'id="doc-suggestions"',
        'id="doc-links"',
        'id="doc-body"',
        "?raw=1",
        "/static/css/_doc_detail.css?v=",
    ):
        assert page_part in body, page_part
    # Стили карточки — в глобальном партиале, а не inline на странице.
    assert ".ds-banner {" not in body


def test_doc_page_comment_toolbar_ignores_sheet_sections(docs_client) -> None:
    """Выделение в документе из шторки не должно открывать комментарий к странице."""
    client, _entry = docs_client
    body = client.get(_DOC_URL).text
    # Защита завязана на id шторки — он обязан совпадать с id в оболочке
    # шторки (_frag/peek_shell.html), которую base.html вставляет в ту же страницу.
    assert "section.closest('#peek')" in body
    assert '<dialog id="peek" class="peek"' in body


def test_doc_page_section_ids_stay_unprefixed(docs_client) -> None:
    """Префикс peek- — только в шторке: страница и её #якоря не меняются."""
    client, _entry = docs_client
    body = client.get(_DOC_URL).text
    assert 'id="section-api"' in body
    assert 'id="api"' in body
    assert 'href="#api"' in body
    assert "peek-api" not in body


def test_doc_peek_404_escapes_key(docs_client) -> None:
    client, entry = docs_client
    r = client.get(f"/p/{entry.name}/docs/x/%3Cb%3Ey?peek=1")
    assert r.status_code == 404
    assert "<b>y" not in r.text
    assert "&lt;b&gt;y" in r.text


def test_doc_show_back_bar_returns_to_referring_task(docs_client) -> None:
    """ADO-149: пришли с карточки задачи — «назад» ведёт к ней."""
    client, entry = docs_client
    page = client.get(
        f"/p/{entry.name}/docs/modules/M1-auth/overview",
        headers={"Referer": f"http://testserver/p/{entry.name}/tasks/X-1"},
    ).text
    assert f'href="/p/{entry.name}/tasks/X-1" data-back' in page
    assert 'class="back-bar-label">X-1</span>' in page


# --- ASI-057: блок «Сессии» ассистента на странице документа ---------------------------


def test_doc_page_shows_sessions_block(assist_demo: None) -> None:  # noqa: F811
    from cod_doc.api.server import app

    def corpus(s: Any, pid: ProjectId) -> None:
        docs.create(
            s, project_id=pid, doc_key="guide", type=DocumentType.GUIDE,
            status=DocumentStatus.DRAFT, title="Guide", author="human:a",
        )  # fmt: skip

    with_db(corpus)
    for i in range(6):
        close_session(open_session("document:guide"), f"итог сессии {i + 1}")
    with TestClient(app, follow_redirects=False) as client:
        r = client.get("/p/demo/docs/guide")
        assert r.status_code == 200, r.text
        start = r.text.index('id="assist-sessions"')
        block = r.text[start : r.text.index("</section>", start)]
        assert "Сессии ассистента" in block
        assert 'href="/p/demo/assist/AS-006"' in block and "итог сессии 6" in block
        assert block.count('href="/p/demo/assist/AS-') == 5
        assert "AS-001" not in block  # самая старая — за пределом пяти
        peek = client.get("/p/demo/docs/guide", params={"peek": 1})
        assert peek.status_code == 200, peek.text
        assert "assist-sessions" not in peek.text


# --- ASI-062: «Развернуть документ» — быстрый ход generate, без прямой записи -------------

_PKG = Path(__file__).resolve().parents[2] / "cod_doc"


def test_expand_route_is_gone(docs_client) -> None:
    client, _entry = docs_client
    r = client.post(f"{_DOC_URL}/expand", data={"intent": ""})
    assert r.status_code in (404, 405), r.text
    hits = [
        p.relative_to(_PKG).as_posix()
        for p in _PKG.rglob("*")
        if p.is_file() and p.suffix in {".py", ".html", ".js", ".md"}
        for literal in ("ai:expand", "agent:expand")
        if literal in p.read_text(encoding="utf-8")
    ]
    assert hits == []


def _empty_doc(s: Any, pid: ProjectId) -> None:
    docs.create(
        s, project_id=pid, doc_key="empty-doc", type=DocumentType.GUIDE,
        status=DocumentStatus.DRAFT, title="Empty", author="human:a", preamble="О чём документ.",
    )  # fmt: skip


def _expand_block(html: str) -> str:
    start = html.find('id="assist-expand"')
    return "" if start < 0 else html[start : html.index("</section>", start)]


def _assist_level(value: AssistAccessLevel) -> None:
    with_db(
        lambda s, pid: policy.policy_set(
            s, pid, caller=LOCAL, access_level=value, cfg=Config.load()
        )
    )
    assist_ui_invalidate("demo")


def test_sparse_doc_offers_expand_quick_action(assist_demo: None) -> None:  # noqa: F811
    from cod_doc.api.server import app

    with_db(_empty_doc)
    with TestClient(app, follow_redirects=False) as client:
        _assist_level(AssistAccessLevel.DRAFT)
        block = _expand_block(client.get("/p/demo/docs/empty-doc").text)
        assert 'action="/p/demo/assist/turn"' in block
        for name, value in (("kind", "document"), ("ref", "empty-doc"), ("mode", "generate"),
                            ("action", "expand")):  # fmt: skip
            assert f'name="{name}" value="{value}"' in block, name
        assert 'name="intent"' in block
        assert "Развернуть документ" in block
        assert "disabled" not in block

        cfg = deps.get_config()
        saved = cfg.llm_adapter, cfg.api_key
        cfg.llm_adapter, cfg.api_key = "openai_compat", ""
        block = _expand_block(client.get("/p/demo/docs/empty-doc").text)
        assert "LLM не настроен на узле" in block
        assert 'type="submit" disabled' in block
        cfg.llm_adapter, cfg.api_key = saved

        _assist_level(AssistAccessLevel.READ)
        block = _expand_block(client.get("/p/demo/docs/empty-doc").text)
        assert block, "при read — блок с пояснением"
        assert 'action="/p/demo/assist/turn"' not in block
        assert "draft" in block
        assert 'href="/p/demo/settings/assist"' in block

        _assist_level(AssistAccessLevel.OFF)
        page = client.get("/p/demo/docs/empty-doc").text
        assert _expand_block(page) == ""
        assert "Развернуть документ" not in page


# --- ASI-080: «Проверить готовность» — быстрый ход check в сайдбаре документа ---------------


def _readiness_block(html: str) -> str:
    start = html.find('id="assist-readiness"')
    return "" if start < 0 else html[start : html.index("</section>", start)]


def test_doc_page_offers_readiness_check(assist_demo: None) -> None:  # noqa: F811
    from cod_doc.api.server import app

    with_db(_empty_doc)
    with TestClient(app, follow_redirects=False) as client:
        _assist_level(AssistAccessLevel.READ)  # check — без операций, уровня read хватает
        block = _readiness_block(client.get("/p/demo/docs/empty-doc").text)
        assert 'action="/p/demo/assist/turn"' in block
        for name, value in (("kind", "document"), ("ref", "empty-doc"), ("mode", "check"),
                            ("action", "check_readiness")):  # fmt: skip
            assert f'name="{name}" value="{value}"' in block, name
        assert "Проверить готовность" in block
        assert "data-assist-open" in block

        peek = client.get("/p/demo/docs/empty-doc", params={"peek": 1}).text
        assert _readiness_block(peek) == ""

        _assist_level(AssistAccessLevel.OFF)
        assert _readiness_block(client.get("/p/demo/docs/empty-doc").text) == ""
