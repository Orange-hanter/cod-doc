"""ADR-004/005/006/008: web pages for Architecture Decision Records."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import Project as ProjectEntity
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import adr_service

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def adr_client(tmp_path: Path, migrate_db):
    repo = tmp_path / "adr-demo"
    (repo / ".cod-doc").mkdir(parents=True)
    db_path = repo / ".cod-doc" / "state.db"
    migrate_db(db_path)

    entry = ProjectEntry(name="adr-demo", path=str(repo))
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
            ProjectEntity(slug="adr-demo", title="Demo", root_path=str(repo), config={})
        )
        proj.created = now
        proj.updated = now
        session.flush()

        adr_service.create(
            session,
            project_id=proj.row_id,
            title="Layered architecture with DIP",
            status="accepted",
            # `decided_at` заполнен нарочно: колонка — `sa.Date`, и до
            # ADO-188 каждая запись с датой роняла список ADR в 500. Фикстура
            # оставляла поле пустым, поэтому весь набор тестов проходил мимо.
            decided_at=date(2026, 4, 5),
            context="LLM-provider abstraction needed",
            decision="4-layer + DIP",
            adr_id="ADR-001",
        )
        adr_service.create(
            session,
            project_id=proj.row_id,
            title="Use SQLite for local-first",
            status="proposed",
            context="docker-free deployment",
            decision="SQLite via SQLAlchemy",
            adr_id="ADR-002",
        )
    engine.dispose()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield client, entry


# ----------------------------------------------------------------- #
# ADR-004: list page                                                 #
# ----------------------------------------------------------------- #


def test_adr_list_renders_both_records(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr")
    assert r.status_code == 200
    assert "ADR-001" in r.text
    assert "ADR-002" in r.text
    assert "Layered architecture" in r.text
    assert "Use SQLite" in r.text


def test_adr_list_status_filter(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr?status=accepted")
    assert r.status_code == 200
    assert "ADR-001" in r.text
    assert "ADR-002" not in r.text


def test_adr_list_shows_status_tag_only_on_draft(adr_client) -> None:  # type: ignore[no-untyped-def]
    """WUI-026: у черновика — метка «ждёт решения» и срок; действующее молчит."""
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr").text
    draft = r.split('data-adr="ADR-002"', 1)[1].split("</article>", 1)[0]
    assert '<span class="l-tag l-tag-warn">ждёт решения</span>' in draft
    assert "ждёт 0 дн" in draft
    accepted = r.split('data-adr="ADR-001"', 1)[1].split("</article>", 1)[0]
    assert "l-tag" not in accepted


def test_adr_list_renders_decided_at(adr_client) -> None:  # type: ignore[no-untyped-def]
    """ADO-188: `sa.Date` приходит в шаблон голой `date`, а не строкой.

    Фильтр ``short_date`` разбирал только `datetime` и `str`, поэтому
    ``/p/<slug>/adr`` отдавал 500 на любом проекте, где у ADR проставлена
    дата решения. Detail-страница не падала — там `decided_at` проходит
    через ``adr_to_dict`` и приезжает строкой.
    """
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr")
    assert r.status_code == 200
    # WUI-026: в строке — короткая дата, полная — в подсказке строки.
    assert 'title="2026-04-05"' in r.text
    assert "5 апр" in r.text


# ----------------------------------------------------------------- #
# ADR-005: detail + new                                              #
# ----------------------------------------------------------------- #


def test_adr_show_renders_full_record(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-001")
    assert r.status_code == 200
    assert "ADR-001" in r.text
    assert "Layered architecture with DIP" in r.text
    assert "4-layer + DIP" in r.text
    # ADR-001 is ACCEPTED — edit form is hidden, deprecate + supersede shown.
    assert 'action="/p/adr-demo/adr/ADR-001/edit"' not in r.text
    assert 'action="/p/adr-demo/adr/ADR-001/deprecate"' in r.text
    # Supersede form lists OTHER ADRs as candidates (ADR-002), not self.
    assert "ADR-002" in r.text


def _adr_copy_payload(body: str) -> list[str]:
    import html
    import re

    m = re.search(r'data-copy="([^"]*)"', body)
    assert m, "чипа-ключа с data-copy нет"
    return html.unescape(m.group(1)).split("\n")


def test_adr_id_chip_copies_summary(adr_client) -> None:  # type: ignore[no-untyped-def]
    """Клик по ключу ADR: название, статус, дата, ссылка, команда CLI.

    Строки «Файл» нет, пока `adr export` не написал проекцию.
    """
    client, entry = adr_client
    body = client.get(f"/p/{entry.name}/adr/ADR-001").text
    assert _adr_copy_payload(body) == [
        "ADR-001 — Layered architecture with DIP",
        "Проект: adr-demo · статус: accepted · решено: 2026-04-05",
        "Ссылка: {origin}/p/adr-demo/adr/ADR-001",
        "CLI: cod-doc adr show ADR-001 -p adr-demo",
    ]
    assert 'data-copy-short="ADR-001"' in body


def test_adr_id_chip_copies_projection_path(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    adr_dir = entry.root / "docs" / "adr"
    adr_dir.mkdir(parents=True)
    (adr_dir / "ADR-001.md").write_text("# ADR-001\n", encoding="utf-8")
    body = client.get(f"/p/{entry.name}/adr/ADR-001").text
    assert "Файл: docs/adr/ADR-001.md" in _adr_copy_payload(body)


def test_accepted_adr_actions_are_russian_kit_buttons(adr_client) -> None:  # type: ignore[no-untyped-def]
    """WUI-032: блок действий принятого ADR — кнопки кита, подтверждение баннером."""
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-001").text
    actions = r.split('id="actions"', 1)[1].split("</section>", 1)[0]
    assert "<h2>Действия</h2>" in actions
    assert (
        'class="l-btn l-btn-secondary" href="/p/adr-demo/adr/new?amends=ADR-001">Уточнить новым ADR<'
        in actions
    )
    assert 'class="l-btn l-btn-secondary" href="#supersede">Заменить старое решение<' in actions
    assert 'class="l-btn l-btn-ghost" href="#deprecate">Снять решение<' in actions
    assert actions.count("l-btn-primary") <= 1
    deprecate = actions.split('id="deprecate"', 1)[1].split("</form>", 1)[0]
    assert '<div class="l-banner l-banner-warn"' in deprecate
    assert ">Снять</button>" in deprecate and "l-btn-danger" in deprecate
    assert "cod-doc adr deprecate ADR-001 -p adr-demo" in deprecate
    supersede = actions.split('id="supersede"', 1)[1].split("</form>", 1)[0]
    assert '<div class="l-banner l-banner-warn"' in supersede
    assert "ADR-002 — Use SQLite for local-first (ждёт решения)" in supersede
    assert "cod-doc adr supersede ADR-001 &lt;ADR&gt; -p adr-demo" in supersede
    for english in ("Deprecate", "Supersede", "Amend with", "Accepted ADRs"):
        assert english not in actions, english


def test_adr_show_template_has_no_browser_confirm() -> None:
    """WUI-032: подтверждения на карточке — баннером в странице, не confirm()."""
    from pathlib import Path

    tpl = Path(__file__).resolve().parents[2] / "cod_doc/templates/web/project/adr_show.html"
    assert "confirm(" not in tpl.read_text(encoding="utf-8")


def test_adr_show_edit_form_for_proposed(adr_client) -> None:  # type: ignore[no-untyped-def]
    """PROPOSED ADRs surface the full edit form."""
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-002")  # status=proposed in fixture
    assert r.status_code == 200
    assert 'action="/p/adr-demo/adr/ADR-002/edit"' in r.text
    # Deprecate / Supersede affordances are NOT shown for PROPOSED.
    assert 'action="/p/adr-demo/adr/ADR-002/deprecate"' not in r.text
    assert 'action="/p/adr-demo/adr/ADR-002/supersede"' not in r.text


def test_adr_edit_rejected_on_accepted(adr_client) -> None:  # type: ignore[no-untyped-def]
    """POST to /edit on an ACCEPTED ADR returns 400 (immutable)."""
    client, entry = adr_client
    r = client.post(
        f"/p/{entry.name}/adr/ADR-001/edit",  # ADR-001 is ACCEPTED
        data={
            "title": "tampering with accepted",
            "status": "accepted",
            "context": "should fail",
        },
        follow_redirects=False,
    )
    assert r.status_code == 400


def test_adr_deprecate_post_transitions(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.post(
        f"/p/{entry.name}/adr/ADR-001/deprecate",
        data={"reason": "obsolete"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    after = client.get(f"/p/{entry.name}/adr/ADR-001")
    assert "deprecated" in after.text
    # Locked-state notice now appears (terminal status).
    assert "Статус «снято» конечный" in after.text


def test_adr_show_404_for_missing(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-999")
    assert r.status_code == 404


def test_adr_new_form_renders(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/new")
    assert r.status_code == 200
    assert "Title" in r.text
    assert "Decision" in r.text or "Decision" in r.text
    # Status select has all 5 options.
    for s in ("proposed", "accepted", "superseded", "deprecated", "rejected"):
        assert s in r.text


def test_adr_new_submit_creates_and_redirects(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.post(
        f"/p/{entry.name}/adr/new",
        data={
            "title": "New decision via web",
            "status": "proposed",
            "context": "Why",
            "decision": "What we picked",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    # Auto-allocated next id should be ADR-003.
    assert r.headers["location"].endswith("/adr/ADR-003")
    # Now follow → detail page rendered.
    detail = client.get(r.headers["location"])
    assert detail.status_code == 200
    assert "New decision via web" in detail.text


def test_adr_edit_updates_fields(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.post(
        f"/p/{entry.name}/adr/ADR-002/edit",
        data={
            "title": "SQLite — accepted",
            "status": "accepted",
            "context": "ctx",
            "decision": "decision",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    after = client.get(f"/p/{entry.name}/adr/ADR-002")
    assert "SQLite — accepted" in after.text
    assert "accepted" in after.text


def test_adr_diagram_attach(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.post(
        f"/p/{entry.name}/adr/ADR-001/diagram",
        data={"title": "Layers", "mermaid": "graph TD; A-->B; B-->C"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    after = client.get(f"/p/{entry.name}/adr/ADR-001")
    assert "Layers" in after.text
    assert "graph TD" in after.text


def test_adr_supersede_post(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    # ADR-002 supersedes ADR-001.
    r = client.post(
        f"/p/{entry.name}/adr/ADR-002/supersede",
        data={"superseded_adr_id": "ADR-001", "reason": "newer thinking"},
        follow_redirects=False,
    )
    assert r.status_code == 303
    # ADR-001 should now show 'superseded' status.
    detail = client.get(f"/p/{entry.name}/adr/ADR-001")
    assert "superseded" in detail.text


# ----------------------------------------------------------------- #
# ADR-006: graph                                                     #
# ----------------------------------------------------------------- #


def test_adr_graph_renders_mermaid(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    # First create a supersede edge so the graph is non-trivial.
    client.post(
        f"/p/{entry.name}/adr/ADR-002/supersede",
        data={"superseded_adr_id": "ADR-001", "reason": "v2"},
        follow_redirects=False,
    )
    r = client.get(f"/p/{entry.name}/adr/graph")
    assert r.status_code == 200
    assert "mermaid" in r.text
    assert "graph LR" in r.text
    assert "ADR_001" in r.text  # node id (dash → underscore)
    assert "ADR_002" in r.text
    # The mermaid edge: literal source has "-->" but Jinja escapes it to "--&gt;".
    assert "ADR_002 --&gt;|заменяет| ADR_001" in r.text
    # Узел окрашен по статусу через classDef, а не эмодзи в подписи.
    assert "]:::superseded" in r.text
    assert "classDef superseded" in r.text


def test_adr_graph_draws_only_chained_nodes(adr_client) -> None:  # type: ignore[no-untyped-def]
    """Одиночные ADR в mermaid не идут — иначе стрелку не найти среди
    несвязанных прямоугольников; они перечислены блоком «Без связей»."""
    client, entry = adr_client
    create = client.post(
        f"/p/{entry.name}/adr/new",
        data={"title": "Unrelated", "status": "proposed"},
        follow_redirects=False,
    )
    assert create.status_code == 303
    client.post(
        f"/p/{entry.name}/adr/ADR-002/supersede",
        data={"superseded_adr_id": "ADR-001"},
        follow_redirects=False,
    )
    r = client.get(f"/p/{entry.name}/adr/graph")
    mermaid = r.text.split('<div class="mermaid adr-graph-canvas">', 1)[1].split("</div>", 1)[0]
    assert "ADR_001" in mermaid
    assert "ADR_003" not in mermaid
    assert "Без связей" in r.text
    assert f'href="/p/{entry.name}/adr/ADR-003"' in r.text
    # Схема — под списками, а не над ними.
    assert r.text.index("Без связей") < r.text.index('<div class="mermaid adr-graph-canvas">')


def test_adr_graph_empty_state(adr_client, tmp_path: Path, migrate_db) -> None:  # type: ignore[no-untyped-def]
    """A fresh project with no ADRs should render an empty-state hint."""
    # The fixture already seeds 2 ADRs but no supersede edges — so 'nodes'
    # are present but 'edges' empty. Just verify the page renders.
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/graph")
    assert r.status_code == 200
    # Even without edges, both nodes show.
    assert "ADR-001" in r.text
    assert "ADR-002" in r.text


# ----------------------------------------------------------------- #
# ADR-008 partial: tabs include ADR link                              #
# ----------------------------------------------------------------- #


def test_project_tabs_include_adr_link(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}")
    assert r.status_code == 200
    # WUI-040: раздел «Решения» в панели ведёт на первую вкладку, ADR — в его строке.
    section = re.search(r'<a href="([^"]+)">Решения</a>', r.text)
    assert section is not None
    page = client.get(section.group(1))
    assert page.status_code == 200
    assert f'href="/p/{entry.name}/adr"' in page.text.split('<nav class="tabs', 1)[1]


# ── ADO-133 / ADO-136 / ADO-135: вёрстка вкладки ────────────────────────


def test_adr_list_uses_shared_component_vocabulary(adr_client) -> None:
    """Список должен выглядеть как остальные таблицы, а не как голый HTML."""
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr")
    assert 'class="l-page-header"' in r.text
    assert 'class="adr-summary"' in r.text
    assert 'class="l-list adr-list"' in r.text
    assert "<table" not in r.text, "WUI-026: строки кита, без шапки таблицы"


def test_adr_list_drops_status_badges(adr_client) -> None:
    """ARG-004: бейдж статуса в строке заменён знаком — строка действующего молчит."""
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr").text
    assert 'class="badge badge-accepted"' not in r
    assert 'class="badge badge-proposed"' not in r


def test_adr_list_filter_works_without_js(adr_client) -> None:
    """Инвариант капабилити §5: формы работают без JS.

    ARG-004: фильтры — ссылки сводки (``?view=``), JS им не нужен.
    """
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr")
    assert "onchange" not in r.text
    assert f'href="/p/{entry.name}/adr?view=pending"' in r.text


def test_adr_list_summary_counts(adr_client) -> None:
    """Сводка: всего, действуют, ждут решения; пустые фильтры не рисуются."""
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr").text
    assert "2 решения · 1 действует · 1 ждёт решения · 0 заменено" in r
    # Счётчик в каждом чипе, и нулевой тоже: «с пробелами 0» — знание, а не пропуск.
    assert '>с пробелами <span class="l-filter-count">0</span>' in r
    assert "?view=replaced" not in r, "чипа заменённых нет, пока заменять нечего"


def test_adr_list_marks_active_filter(adr_client) -> None:
    client, entry = adr_client
    unfiltered = client.get(f"/p/{entry.name}/adr").text
    assert f'l-filter-active" href="/p/{entry.name}/adr" aria-current="true"' in unfiltered
    filtered = client.get(f"/p/{entry.name}/adr?view=pending").text
    assert (
        f'l-filter-active" href="/p/{entry.name}/adr?view=pending" aria-current="true"' in filtered
    )
    assert f'l-filter-active" href="/p/{entry.name}/adr" aria-current' not in filtered
    assert "ADR-002" in filtered
    assert "ADR-001" not in filtered


def test_adr_supersede_relation_visible_on_list_and_detail(adr_client) -> None:
    """Связь «кем заменён» видна там, где читают, а не только на графе.

    ARG-004: заменённое строкой по умолчанию не показывается — на него ведёт
    пометка «replaces» у преемника; само оно — в фильтре «replaced».
    """
    client, entry = adr_client
    client.post(
        f"/p/{entry.name}/adr/ADR-002/supersede",
        data={"superseded_adr_id": "ADR-001", "reason": "v2"},
        follow_redirects=False,
    )
    listing = client.get(f"/p/{entry.name}/adr").text
    assert 'data-adr="ADR-001"' not in listing
    assert "<span>заменяет <a" in listing
    assert 'data-target="ADR-001"' in listing
    replaced = client.get(f"/p/{entry.name}/adr?view=replaced").text
    assert "adr-row-closed" in replaced
    assert "<span>заменено в <a" in replaced
    old = client.get(f"/p/{entry.name}/adr/ADR-001").text
    assert "Не действует." in old
    assert f'href="/p/{entry.name}/adr/ADR-002"' in old
    new = client.get(f"/p/{entry.name}/adr/ADR-002").text
    side = new.split('class="adr-side-block adr-links"', 1)[1]
    assert "заменяет</div>" in side and f'href="/p/{entry.name}/adr/ADR-001"' in side
    assert "Не действует." not in new


def test_adr_show_task_link_to_missing_task_is_kept(adr_client) -> None:
    """Ссылка из ADR на задачу, которой нет в БД, не роняет страницу и не
    пропадает: сама ссылка — факт, а название подставить неоткуда."""
    client, entry = adr_client
    engine = make_engine(f"sqlite:///{entry.path}/.cod-doc/state.db")
    with transactional(make_session_factory(engine)) as session:
        proj = ProjectRepository(session).get_by_slug("adr-demo")
        assert proj is not None
        assert proj.row_id is not None
        adr_service.link_task(session, project_id=proj.row_id, adr_id="ADR-001", task_id="ADO-999")
    engine.dispose()

    r = client.get(f"/p/{entry.name}/adr/ADR-001")
    assert r.status_code == 200
    assert f'href="/p/{entry.name}/tasks/ADO-999"' in r.text
    assert "задача не найдена" in r.text


def test_adr_list_row_and_title_are_clickable(adr_client) -> None:
    """ADO-133: клик по строке, а не только по ID.

    Растянутая ссылка вместо `onclick` — работает без JS.
    """
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr")
    # Растянутая ссылка кита (`l-row-link`) накрывает строку целиком, с заголовком.
    assert f'class="l-row-link" href="/p/{entry.name}/adr/ADR-001"' in r.text


def test_adr_list_empty_state_when_filter_matches_nothing(adr_client) -> None:
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr?status=rejected")
    assert r.status_code == 200
    assert 'class="l-empty"' in r.text
    assert "ADR-001" not in r.text


def test_adr_show_header_by_mockup(adr_client) -> None:
    """WUI-026: мета-строка (ключ, статус словом, автор · создан · полка) и H1 дисплейным."""
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-001").text
    meta = r.split('class="adr-meta"', 1)[1].split("</div>", 1)[0]
    assert '<span class="l-tag l-tag-ok" title="accepted">действует</span>' in meta
    assert "решено 5 апр" in meta and "без темы" in meta
    assert '<h1 class="l-page-title">Layered architecture with DIP</h1>' in r
    assert 'class="task-card-header"' in r


def test_adr_show_form_fields_are_styleable(adr_client) -> None:
    """`.field` и `.form-actions` имеют правила ТОЛЬКО под `.settings-form`.

    Без этого предка классы снова оказались бы мёртвыми — ровно та ошибка,
    из-за которой вкладка и выглядела как голый HTML.
    """
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-002")  # proposed → форма Edit
    assert 'class="settings-form"' in r.text
    assert 'class="field"' in r.text
    assert 'class="form-actions"' in r.text


def test_adr_show_back_bar_with_neighbours(adr_client) -> None:
    """ADO-135 → ADO-149: липкая полоса «назад» с соседними решениями."""
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-001")
    assert 'class="back-bar"' in r.text
    assert f'href="/p/{entry.name}/adr" data-back' in r.text
    assert 'class="back-bar-label">ADR</span>' in r.text
    assert f'href="/p/{entry.name}/adr/ADR-002" rel="next"' in r.text
    assert "adr-back" not in r.text


def test_adr_new_form_uses_settings_form(adr_client) -> None:
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/new")
    assert 'class="settings-form"' in r.text
    assert 'class="field"' in r.text
    assert 'class="form-actions"' in r.text


def test_no_dead_adr_selectors() -> None:
    """Acceptance ADO-133: мёртвых селекторов не осталось.

    Каждый класс `adr-*`, встречающийся в шаблонах, обязан иметь правило в CSS,
    и наоборот. До этой задачи все 18 классов были без правил — страница
    рисовалась браузерным дефолтом.
    """
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[2] / "cod_doc"
    class_re = re.compile(r"\badr-[a-z0-9-]+")

    in_templates: set[str] = set()
    for tpl in (root / "templates" / "web").rglob("*.html"):
        for m in class_re.finditer(tpl.read_text(encoding="utf-8")):
            in_templates.add(m.group(0))

    css = "".join(p.read_text(encoding="utf-8") for p in (root / "static").rglob("*.css"))
    styled = {m.group(0) for m in class_re.finditer(css)}

    # `adr-ref` рождается в рендерере, а не в шаблоне — учитываем отдельно.
    in_templates.add("adr-ref")
    # ARG-004: классы знаков и колонки «когда» выбирает роут списка.
    pages = root / "api" / "web" / "pages" / "adr.py"
    in_templates |= {m.group(0) for m in class_re.finditer(pages.read_text(encoding="utf-8"))}

    unstyled = sorted(in_templates - styled)
    assert not unstyled, f"классы без единого CSS-правила: {unstyled}"

    unused = sorted(styled - in_templates)
    assert not unused, f"правила без употребления в шаблонах: {unused}"


# ── ADO-229: суть решения в начале карточки ─────────────────────────────


def _set_decision(entry: ProjectEntry, adr_id: str, decision: str) -> None:
    engine = make_engine(f"sqlite:///{entry.path}/.cod-doc/state.db")
    with transactional(make_session_factory(engine)) as session:
        proj = ProjectRepository(session).get_by_slug("adr-demo")
        assert proj is not None
        assert proj.row_id is not None
        adr_service.update(
            session,
            project_id=proj.row_id,
            adr_id=adr_id,
            title="Use SQLite for local-first",
            status="proposed",
            decision=decision,
        )
    engine.dispose()


def test_adr_brief_falls_back_to_first_paragraph(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-001").text
    assert 'class="adr-brief-lead">4-layer + DIP</p>' in r


def test_adr_brief_absent_without_decision(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    _set_decision(entry, "ADR-002", "")
    r = client.get(f"/p/{entry.name}/adr/ADR-002").text
    assert "adr-brief" not in r


# ── ADO-230: Referenced by ──────────────────────────────────────────────


def test_adr_show_lists_referencing_adrs(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    _set_decision(entry, "ADR-002", "Опирается на ADR-001.")
    r = client.get(f"/p/{entry.name}/adr/ADR-001").text
    block = r.split(">ссылаются</div>", 1)[1].split(">задачи</div>", 1)[0]
    assert f'href="/p/{entry.name}/adr/ADR-002"' in block
    empty = client.get(f"/p/{entry.name}/adr/ADR-002").text
    block = empty.split(">ссылаются</div>", 1)[1].split(">задачи</div>", 1)[0]
    assert '<p class="adr-side-none">нет</p>' in block


# ── ADO-231: история правок ─────────────────────────────────────────────


def _history_count(html: str) -> int:
    label = html.split('История<span class="l-label-count">', 1)[1]
    return int(label.split("<", 1)[0])


def test_adr_show_links_revision_history(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    before = client.get(f"/p/{entry.name}/adr/ADR-002").text
    assert "/revisions?entity_kind=adr&amp;entity_id=" in before
    _set_decision(entry, "ADR-002", "Новая формулировка")
    after = client.get(f"/p/{entry.name}/adr/ADR-002").text
    assert _history_count(after) == _history_count(before) + 1

    url = after.split('href="/p/adr-demo/revisions?', 1)[1].split('"', 1)[0].replace("&amp;", "&")
    page = client.get(f"/p/{entry.name}/revisions?{url}")
    assert page.status_code == 200


# ── ADO-232: пропущенная дата у accepted ─────────────────────────────────


def test_adr_list_flags_accepted_without_date(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    client.post(
        f"/p/{entry.name}/adr/new",
        data={"title": "Undated", "status": "accepted", "decision": "d"},
        follow_redirects=False,
    )
    r = client.get(f"/p/{entry.name}/adr").text
    assert r.count("adr-date-missing") == 1, "proposed без даты — норма, не пробел"


# ── ADO-233: mermaid без CDN ────────────────────────────────────────────


def test_mermaid_loads_from_vendored_static(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    client.post(
        f"/p/{entry.name}/adr/ADR-002/supersede",
        data={"superseded_adr_id": "ADR-001"},
        follow_redirects=False,
    )
    r = client.get(f"/p/{entry.name}/adr/graph").text
    assert '"/static/vendor/mermaid.min.js?v=' in r
    assert "cdn.jsdelivr.net/npm/mermaid" not in r
    # ADO-234: узлы кликабельны нашим скриптом, а не ослабленным mermaid.
    assert 'class="mermaid adr-graph-canvas"' in r
    assert "mermaid:rendered" in r
    assert "securityLevel: 'strict'" in r
    asset = client.get("/static/vendor/mermaid.min.js")
    assert asset.status_code == 200
    assert 'globalThis["mermaid"]' in asset.text


# ── ADO-235: форма — подсказки и предпросмотр ───────────────────────────


def test_adr_new_form_hints_and_next_id(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/new").text
    assert 'placeholder="ADR-003"' in r
    assert r.count('class="adr-hint"') >= 4
    assert f'hx-post="/p/{entry.name}/adr/preview"' in r


def test_adr_preview_renders_without_saving(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.post(
        f"/p/{entry.name}/adr/preview",
        data={
            "decision": "### Пункт\n\n**важно** <script>alert(1)</script> ADR-001",
            "context": "",
        },
    )
    assert r.status_code == 200
    assert ">Decision</h2>" in r.text
    assert ">Context</h2>" not in r.text, "пустой раздел не показываем"
    assert "<strong>важно</strong>" in r.text
    assert "<script>" not in r.text and "&lt;script&gt;" in r.text
    assert f'href="/p/{entry.name}/adr/ADR-001"' in r.text
    listing = client.get(f"/p/{entry.name}/adr").text
    assert "ADR-003" not in listing


def test_adr_edit_form_has_preview(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-002").text  # proposed → Edit
    assert 'class="adr-preview"' in r
    assert "SQLite via SQLAlchemy</textarea>" in r


# ── ADO-236: автор в подсказке, сайдбар сворачивается ───────────────────


def test_adr_list_author_moves_to_tooltip(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr").text
    assert "<th>Author</th>" not in r and ">Author<" not in r
    # У черновика без даты решения подсказка строки — дата заведения.
    assert 'title="заведено ' in r


def test_adr_show_sidebar_is_collapsible(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-001").text
    # Без JS блок раскрыт: сворачивает его только скрипт на узком экране.
    assert '<details class="adr-side-toggle" open>' in r
    assert "matchMedia('(max-width: 960px)')" in r


# ── ARG-004: сигналы списка ──────────────────────────────────────────────


def _relate(entry, from_id: str, to_id: str, kind: str) -> None:  # type: ignore[no-untyped-def]
    from pathlib import Path

    db = Path(entry.path) / ".cod-doc" / "state.db"
    engine = make_engine(f"sqlite:///{db}")
    with transactional(make_session_factory(engine)) as session:
        proj = ProjectRepository(session).get_by_slug("adr-demo")
        assert proj is not None and proj.row_id is not None
        adr_service.relate(
            session, project_id=proj.row_id, from_adr_id=from_id, to_adr_id=to_id, kind=kind
        )
    engine.dispose()


def test_adr_list_when_column(adr_client) -> None:  # type: ignore[no-untyped-def]
    """«Когда»: дата у действующего, срок ожидания у черновика, «no date» у пробела."""
    client, entry = adr_client
    client.post(
        f"/p/{entry.name}/adr/new",
        data={"title": "Undated", "status": "accepted", "decision": "d"},
        follow_redirects=False,
    )
    r = client.get(f"/p/{entry.name}/adr").text
    assert "5 апр" in r
    assert '<span class="l-mono adr-when adr-when-waiting">ждёт 0 дн</span>' in r
    assert '<span class="l-mono adr-when adr-date-missing">нет даты</span>' in r


def test_adr_list_facts_only_on_flagged_rows(adr_client) -> None:  # type: ignore[no-untyped-def]
    """Строка фактов — у черновика и у записи с пробелом; действующее молчит."""
    client, entry = adr_client
    client.post(
        f"/p/{entry.name}/adr/new",
        data={"title": "Undated", "status": "accepted", "decision": "d"},
        follow_redirects=False,
    )
    r = client.get(f"/p/{entry.name}/adr").text
    assert r.count('class="l-row-meta adr-row-sub"') == 2  # ADR-002 (proposed) и ADR-003 (без даты)
    assert '<span class="adr-fact-gap">принято без даты решения</span>' in r
    # Черновик: автор · документы · задачи · связи (макет WUI-026).
    assert "<span>human · 0 разделов · 0 задач · 0 связей</span>" in r
    gaps = client.get(f"/p/{entry.name}/adr?view=gaps").text
    assert 'data-adr="ADR-003"' in gaps
    assert 'data-adr="ADR-001"' not in gaps


def test_adr_list_relation_notes(adr_client) -> None:  # type: ignore[no-untyped-def]
    """Пометки связей: исходящие всегда, входящая amends — только от не-черновика."""
    client, entry = adr_client
    _relate(entry, "ADR-002", "ADR-001", "amends")  # ADR-002 — proposed
    r = client.get(f"/p/{entry.name}/adr").text
    assert "<span>уточнит <a" in r
    assert "уточнён в" not in r
    assert "adr-rel-link" in r
    assert "HOLD_MS = 2000" in r  # подсветка связанной строки гаснет сама


# ── ARG-006: связи «уточняет» / «опирается на» на графе ─────────────────


def test_adr_graph_draws_relations_with_their_arrows(adr_client) -> None:  # type: ignore[no-untyped-def]
    """Пунктир — уточняет, толстая — опирается на; узлы связей уходят из «Без связей»."""
    from pathlib import Path

    client, entry = adr_client
    created = client.post(
        f"/p/{entry.name}/adr/new",
        data={"title": "Builds on 002", "status": "proposed"},
        follow_redirects=False,
    )
    assert created.status_code == 303
    db = Path(entry.path) / ".cod-doc" / "state.db"
    factory = make_session_factory(make_engine(f"sqlite:///{db}"))
    with transactional(factory) as session:
        proj = ProjectRepository(session).get_by_slug("adr-demo")
        assert proj is not None and proj.row_id is not None
        adr_service.relate(
            session,
            project_id=proj.row_id,
            from_adr_id="ADR-002",
            to_adr_id="ADR-001",
            kind="amends",
        )
        adr_service.relate(
            session,
            project_id=proj.row_id,
            from_adr_id="ADR-003",
            to_adr_id="ADR-002",
            kind="depends_on",
        )

    r = client.get(f"/p/{entry.name}/adr/graph")
    assert r.status_code == 200
    mermaid = r.text.split('<div class="mermaid adr-graph-canvas">', 1)[1].split("</div>", 1)[0]
    assert "ADR_002 -.-&gt;|уточняет| ADR_001" in mermaid
    assert "ADR_003 ==&gt;|опирается на| ADR_002" in mermaid
    # Все три ADR связаны — секции «Без связей» нет вовсе.
    assert "Без связей" not in r.text
    assert "adr-graph-legend" in r.text


#: Эмодзи-кодпойнты: астральные пиктограммы, селектор VS16 (делает эмодзи из
#: ⚠ и ✏) и BMP-символы с эмодзи-отрисовкой по умолчанию (✅ ❌ ⚪ ⭐ …).
#: Знаки кита (✦ ✕ ⌘ ⌄) сюда не входят — это текстовые глифы.
_EMOJI = re.compile(
    "[\U0001f000-\U0001faff\ufe0f\u2705\u274c\u274e\u2753-\u2755\u2757"
    "\u2795-\u2797\u27b0\u27bf\u231a\u231b\u23e9-\u23ec\u23f0\u23f3"
    "\u25fd\u25fe\u2614\u2615\u26a1\u26aa\u26ab\u26bd\u26be\u26c4\u26c5"
    "\u26ce\u26d4\u26ea\u26f2\u26f3\u26f5\u26fa\u26fd\u2b1b\u2b1c\u2b50\u2b55]"
)


def test_adr_graph_ledger_without_emoji_or_english(adr_client) -> None:  # type: ignore[no-untyped-def]
    """WUI-031: статусы — метки кита словами списка, подписи русские, эмодзи нет."""
    client, entry = adr_client
    client.post(f"/p/{entry.name}/adr/new", data={"title": "Alone", "status": "proposed"})
    client.post(
        f"/p/{entry.name}/adr/ADR-002/supersede",
        data={"superseded_adr_id": "ADR-001"},
        follow_redirects=False,
    )
    r = client.get(f"/p/{entry.name}/adr/graph")
    assert r.status_code == 200
    assert _EMOJI.findall(r.text) == []
    assert '<span class="l-tag l-tag-warn">ждёт решения</span>' in r.text
    assert '<span class="l-tag l-tag-neutral">заменено</span>' in r.text
    assert 'class="l-legend"' in r.text
    for english in ("Linked", "Standalone", "Mermaid source", "Decision graph", "badge-"):
        assert english not in r.text, english


# ── ARG-005: карточка — «Needs a decision», принятие, связи ──────────────


def _adr_row(entry, adr_id: str):  # type: ignore[no-untyped-def]
    from pathlib import Path

    db = Path(entry.path) / ".cod-doc" / "state.db"
    engine = make_engine(f"sqlite:///{db}")
    with transactional(make_session_factory(engine)) as session:
        proj = ProjectRepository(session).get_by_slug("adr-demo")
        assert proj is not None and proj.row_id is not None
        row = adr_service.get(session, proj.row_id, adr_id)
        assert row is not None
        out = {"status": row.status, "decided_at": row.decided_at}
    engine.dispose()
    return out


def test_proposed_card_shows_decision_context(adr_client) -> None:  # type: ignore[no-untyped-def]
    """ADR-002 (proposed) уточнит ADR-001; ADR-003 опирается на ADR-002."""
    client, entry = adr_client
    client.post(
        f"/p/{entry.name}/adr/new",
        data={"title": "Builds on 002", "status": "proposed"},
        follow_redirects=False,
    )
    _relate(entry, "ADR-002", "ADR-001", "amends")
    _relate(entry, "ADR-003", "ADR-002", "depends_on")
    r = client.get(f"/p/{entry.name}/adr/ADR-002").text
    assert "Нужно решение · ждёт 0 дней." in r
    assert "получит «уточнён в» этим ADR; оба остаются в силе" in r
    assert "опирается на этот ADR — его примут после" in r
    # Полнота записи: Альтернативы и Последствия пусты.
    assert '<span class="adr-record-ok">Контекст</span>' in r
    assert '<span class="adr-record-gap">Альтернативы</span>' in r
    assert f'action="/p/{entry.name}/adr/ADR-002/accept"' in r
    assert "confirm(" not in r.split('class="adr-decide-bar"', 1)[1].split("</article>", 1)[0]


def test_accepted_card_has_no_decision_block(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-001").text
    assert "Нужно решение" not in r
    assert "adr-decide-bar" not in r
    assert f'href="/p/{entry.name}/adr/new?amends=ADR-001"' in r


def test_accept_from_card_stamps_today(adr_client) -> None:  # type: ignore[no-untyped-def]
    """Без даты в форме сервис ставит сегодняшнюю (ARG-002); повтор — 409."""
    from datetime import UTC, datetime

    client, entry = adr_client
    resp = client.post(f"/p/{entry.name}/adr/ADR-002/accept", data={}, follow_redirects=False)
    assert resp.status_code == 303
    row = _adr_row(entry, "ADR-002")
    assert row == {"status": "accepted", "decided_at": datetime.now(UTC).date()}
    again = client.post(f"/p/{entry.name}/adr/ADR-002/accept", data={}, follow_redirects=False)
    assert again.status_code == 409


def test_accept_from_card_keeps_given_date(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    resp = client.post(
        f"/p/{entry.name}/adr/ADR-002/accept",
        data={"decided_at": "2026-09-30"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert _adr_row(entry, "ADR-002")["decided_at"] == date(2026, 9, 30)


def test_reject_from_card(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    resp = client.post(
        f"/p/{entry.name}/adr/ADR-002/reject",
        data={"reason": "covered by ADR-001"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert _adr_row(entry, "ADR-002")["status"] == "rejected"


def test_accepted_card_shows_proposed_amendment(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    _relate(entry, "ADR-002", "ADR-001", "amends")
    r = client.get(f"/p/{entry.name}/adr/ADR-001").text
    assert "Предложено уточнение." in r
    assert "уточнит это решение" in r
    assert "предлагает уточнение" in r  # сайдбар «Связи»


def test_amend_with_new_adr_records_relation(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    form = client.get(f"/p/{entry.name}/adr/new?amends=ADR-001").text
    assert '<input type="hidden" name="amends" value="ADR-001">' in form
    resp = client.post(
        f"/p/{entry.name}/adr/new",
        data={"title": "Narrower layering", "status": "proposed", "amends": "ADR-001"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    card = client.get(resp.headers["location"]).text
    assert "уточнит" in card
    assert f'href="/p/{entry.name}/adr/ADR-001"' in card


def test_alternative_titles_from_live_formats() -> None:
    """Названия альтернатив из двух форм живого реестра: жирный абзац и список."""
    from cod_doc.api.web.pages.adr import _alternative_titles

    adr_016 = (
        "**A. Общая PostgreSQL (ADR-010 / RFC 23).** Отвергнуто как командный путь: нет офлайна.\n\n"
        "**B. Синхронизация файла state.db (облачная папка, rsync, S3 целиком).** Отвергнуто."
    )
    assert _alternative_titles(adr_016) == [
        "Общая PostgreSQL (ADR-010 / RFC 23)",
        "Синхронизация файла state.db (облачная папка, rsync, S3 целиком)",
    ]
    adr_009 = (
        "1. TencentDB-Agent-Memory (Tencent, TypeScript) — иерархическая память.\n\n"
        "2. Mem0 (Python, pip install mem0ai) — абстракция памяти."
    )
    assert _alternative_titles(adr_009) == [
        "TencentDB-Agent-Memory (Tencent, TypeScript)",
        "Mem0 (Python, pip install mem0ai)",
    ]
    assert _alternative_titles("Просто абзац прозы без перечисления.") == []


# ── ARG-009/010: полки в списке, страница «Shelves», выбор полки ────────


def _shelf(client, entry, **data: str) -> int:  # type: ignore[no-untyped-def]
    resp = client.post(f"/p/{entry.name}/adr/shelves", data=data, follow_redirects=False)
    return int(resp.status_code)


def _shelf_names(html: str) -> list[str]:
    import re

    return re.findall(r'class="l-group-title" title="[^"]*">([^<]+)<', html)


def _adr_order(html: str) -> list[str]:
    import re

    return re.findall(r'data-adr="(ADR-[^"]+)"', html)


def test_list_is_flat_without_shelves(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr").text
    assert 'class="adr-shelf-head"' not in r
    assert f'href="/p/{entry.name}/adr/shelves"' in r


def test_list_groups_by_shelf_in_order(adr_client) -> None:  # type: ignore[no-untyped-def]
    """Полки в заданном порядке, «No topic» последней, пустая полка скрыта."""
    client, entry = adr_client
    assert _shelf(client, entry, action="create", name="Storage", includes="SQLite") == 303
    assert _shelf(client, entry, action="create", name="Empty shelf") == 303
    assert _shelf(client, entry, action="create", name="Architecture") == 303
    assert _shelf(client, entry, action="move", name="Architecture", position="0") == 303
    client.post(f"/p/{entry.name}/adr/ADR-001/topic", data={"topic": "Architecture"})
    r = client.get(f"/p/{entry.name}/adr").text
    assert _shelf_names(r) == ["Architecture", "Без темы"]
    assert "Empty shelf" not in r
    assert _adr_order(r) == ["ADR-001", "ADR-002"]
    # Фильтр «awaiting decision» оставляет только полку с черновиком.
    pending = client.get(f"/p/{entry.name}/adr?view=pending").text
    assert _shelf_names(pending) == ["Без темы"]


def _shelve(client, entry, shelves: list[str], loose: int) -> None:  # type: ignore[no-untyped-def]
    """ADR-001, ADR-002 и новые черновики — по одному на полку; ``loose`` — без темы."""
    for _ in range(len(shelves) - 2 + loose):
        client.post(f"/p/{entry.name}/adr/new", data={"title": "Draft", "status": "proposed"})
    for i, name in enumerate(shelves, start=1):
        assert _shelf(client, entry, action="create", name=name) == 303
        client.post(f"/p/{entry.name}/adr/ADR-{i:03d}/topic", data={"topic": name})


def test_list_folds_shelves_beyond_threshold(adr_client) -> None:  # type: ignore[no-untyped-def]
    """WUI-034: после SHELF_FOLD_AFTER полок хвост свёрнут в l-more со счётом."""
    from cod_doc.api.web.pages.adr import SHELF_FOLD_AFTER

    assert SHELF_FOLD_AFTER == 4
    client, entry = adr_client
    _shelve(client, entry, ["A", "B", "C", "D", "E"], loose=1)  # + «Без темы» = 6 полок
    r = client.get(f"/p/{entry.name}/adr").text
    head, tail = r.split('<details class="l-more" data-filter-group>', 1)
    assert "<summary>ещё 2 полки · 2 решения</summary>" in tail
    assert _shelf_names(head) == ["A", "B", "C", "D"]
    assert _shelf_names(tail) == ["E", "Без темы"]
    assert _adr_order(tail) == ["ADR-005", "ADR-006"]
    # Под чипом-фильтром всё развёрнуто: без принятого ADR-001 полок всё ещё 5.
    pending = client.get(f"/p/{entry.name}/adr?view=pending").text
    assert 'class="l-more"' not in pending
    assert len(_shelf_names(pending)) == 5


def test_list_has_no_shelf_tail_at_threshold(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    _shelve(client, entry, ["A", "B", "C"], loose=1)  # + «Без темы» = 4 полки
    r = client.get(f"/p/{entry.name}/adr").text
    assert len(_shelf_names(r)) == 4
    assert 'class="l-more"' not in r
    assert "ещё" not in r


def test_shelf_head_shows_includes(adr_client) -> None:  # type: ignore[no-untyped-def]
    """WUI-026: состав полки («входит») — справа в заголовке группы."""
    client, entry = adr_client
    _shelf(client, entry, action="create", name="Storage", includes="SQLite, PostgreSQL")
    client.post(f"/p/{entry.name}/adr/ADR-002/topic", data={"topic": "Storage"})
    r = client.get(f"/p/{entry.name}/adr").text
    assert '<span class="l-group-meta">SQLite, PostgreSQL</span>' in r


def test_shelf_text_is_html_escaped(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    payload = "<script>alert(1)</script>"
    _shelf(client, entry, action="create", name="Storage", includes=payload)
    client.post(f"/p/{entry.name}/adr/ADR-002/topic", data={"topic": "Storage"})
    for page in (f"/p/{entry.name}/adr", f"/p/{entry.name}/adr/shelves"):
        r = client.get(page).text
        assert payload not in r
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r


def test_shelf_name_is_normalised(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    assert _shelf(client, entry, action="create", name="  Storage  ") == 303
    resp = client.post(
        f"/p/{entry.name}/adr/ADR-001/topic", data={"topic": " Storage "}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert _shelf(client, entry, action="delete", name=" Storage") == 303


def test_move_keeps_keyboard_focus_on_moved_shelf(adr_client) -> None:  # type: ignore[no-untyped-def]
    """После ↑/↓ фокус возвращается на стрелку той же полки, а у края — на соседнюю."""
    client, entry = adr_client
    for name in ("Storage", "Agent", "Team"):
        _shelf(client, entry, action="create", name=name)

    def focused(html: str) -> list[str]:
        return re.findall(r'autofocus aria-label="([^"]+)"', html)

    def target(location: str) -> tuple[str, dict[str, list[str]]]:
        from urllib.parse import parse_qs, urlsplit

        parts = urlsplit(location)
        return parts.path, parse_qs(parts.query)

    resp = client.post(
        f"/p/{entry.name}/adr/shelves",
        data={"action": "move", "name": "Agent", "position": "2", "from_position": "1"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert target(resp.headers["location"]) == (
        f"/p/{entry.name}/adr/shelves",
        {"moved": ["Agent"], "dir": ["down"]},
    )
    # Agent теперь последний: ↓ заблокирована, фокус — на ↑.
    assert focused(client.get(resp.headers["location"]).text) == ["Выше: Agent"]

    resp = client.post(
        f"/p/{entry.name}/adr/shelves",
        data={"action": "move", "name": "Team", "position": "0", "from_position": "2"},
        follow_redirects=False,
    )
    assert target(resp.headers["location"]) == (
        f"/p/{entry.name}/adr/shelves",
        {"moved": ["Team"], "dir": ["up"]},
    )
    assert focused(client.get(resp.headers["location"]).text) == ["Ниже: Team"]

    # В середине списка фокус — на той же стрелке.
    page = client.get(f"/p/{entry.name}/adr/shelves?moved=Storage&dir=up").text
    assert focused(page) == ["Выше: Storage"]
    # Мусор в dir фокус не ставит, а страница рисуется как обычно.
    junk = client.get(f"/p/{entry.name}/adr/shelves?moved=Storage&dir=x")
    assert junk.status_code == 200
    assert focused(junk.text) == []
    assert all(f'aria-label="Выше: {n}' in junk.text for n in ("Storage", "Agent", "Team"))
    # moved только сравнивается с именем полки и в разметку не попадает.
    payload = '"><script>alert(1)</script>'
    page = client.get(f"/p/{entry.name}/adr/shelves", params={"moved": payload, "dir": "up"}).text
    # moved не выводится ни сырым, ни экранированным — его в разметке нет вовсе.
    assert payload not in page
    assert "&#34;&gt;&lt;script" not in page
    assert "&quot;&gt;&lt;script" not in page
    assert "alert(1)" not in page
    assert focused(page) == []
    # Ручной POST без исходной позиции двигает полку, но фокус не ставит.
    bare = client.post(
        f"/p/{entry.name}/adr/shelves",
        data={"action": "move", "name": "Storage", "position": "0"},
        follow_redirects=False,
    )
    assert target(bare.headers["location"]) == (f"/p/{entry.name}/adr/shelves", {})


def test_shelves_page_lifecycle(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    _shelf(client, entry, action="create", name="Storage")
    client.post(f"/p/{entry.name}/adr/ADR-001/topic", data={"topic": "Storage"})
    page = client.get(f"/p/{entry.name}/adr/shelves").text
    assert "Удалить полку «Storage»? 1 ADR переедет в «Без темы»." in page
    assert "confirm(" not in page
    assert _shelf(client, entry, action="update", name="Storage", new_name="Data") == 303
    assert _shelf(client, entry, action="delete", name="Data") == 303
    card = client.get(f"/p/{entry.name}/adr/ADR-001").text
    assert "Полок пока нет" in card
    gone = client.post(f"/p/{entry.name}/adr/shelves", data={"action": "delete", "name": "Data"})
    assert gone.status_code == 404
    assert gone.json()["detail"] == "ADR topic 'Data' not found"
    bad = client.post(f"/p/{entry.name}/adr/shelves", data={"action": "explode", "name": "x"})
    assert bad.status_code == 400
    assert bad.json()["detail"] == "unknown shelf action"
    nowhere = client.post(f"/p/{entry.name}/adr/shelves", data={"action": "move", "name": "x"})
    assert nowhere.status_code == 400
    assert nowhere.json()["detail"] == "move needs a position"


def test_card_moves_adr_between_shelves(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    _shelf(client, entry, action="create", name="Storage")
    resp = client.post(
        f"/p/{entry.name}/adr/ADR-001/topic", data={"topic": "Storage"}, follow_redirects=False
    )
    assert resp.status_code == 303
    card = client.get(f"/p/{entry.name}/adr/ADR-001").text
    assert '<option value="Storage" selected>Storage</option>' in card
    missing = client.post(f"/p/{entry.name}/adr/ADR-001/topic", data={"topic": "Nope"})
    assert missing.status_code == 404
    assert missing.json()["detail"] == "ADR topic 'Nope' not found"


def test_new_form_puts_adr_on_shelf(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    _shelf(client, entry, action="create", name="Storage")
    client.post(f"/p/{entry.name}/adr/ADR-001/topic", data={"topic": "Storage"})
    # «Amend with a new ADR» предлагает полку исходного решения.
    form = client.get(f"/p/{entry.name}/adr/new?amends=ADR-001").text
    assert '<option value="Storage" selected>Storage</option>' in form
    resp = client.post(
        f"/p/{entry.name}/adr/new",
        data={"title": "Shelved", "status": "proposed", "topic": "Storage"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    card = client.get(resp.headers["location"]).text
    assert '<option value="Storage" selected>Storage</option>' in card


# ── ADR-049: brief = вводный абзац решения, пункты — в навигации ─────────


def test_adr_brief_is_lead_paragraph_not_heading_list(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    _set_decision(
        entry,
        "ADR-002",
        "Один код на позицию, из него — все идентификаторы.\n\n### 1. Код позиции\n\nтело\n\n"
        "### 2. Реестр\n\nтело\n",
    )
    r = client.get(f"/p/{entry.name}/adr/ADR-002").text
    assert (
        'class="adr-brief-lead l-clamp-3">Один код на позицию, из него — все идентификаторы.</p>'
        in r
    )
    assert "adr-brief-points" not in r


def test_adr_brief_absent_when_decision_opens_with_heading(adr_client) -> None:  # type: ignore[no-untyped-def]
    """Абзац под первым заголовком — содержание пункта, а не суть решения."""
    client, entry = adr_client
    _set_decision(entry, "ADR-002", "### 1. Код позиции\n\nтело пункта\n\n### 2. Реестр\n")
    r = client.get(f"/p/{entry.name}/adr/ADR-002").text
    assert "adr-brief" not in r


def test_adr_side_nav_lists_decision_headings(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    _set_decision(
        entry,
        "ADR-002",
        "Суть.\n\n### 1. `audit_log` — снять\n\nтело\n\n```\n### не заголовок\n```\n\n"
        "### 2. run_id — оставить\n",
    )
    r = client.get(f"/p/{entry.name}/adr/ADR-002").text
    nav = r.split("На странице", 1)[1].split("</nav>", 1)[0]
    sub = nav.split('class="adr-side-toc"', 1)[1].split("</ul>", 1)[0]
    assert sub.count("<li>") == 2, "заголовок внутри code fence пунктом не считается"
    assert "<code>audit_log</code> — снять" in sub
    anchor = sub.split('href="#', 1)[1].split('"', 1)[0]
    assert f'id="{anchor}"' in r


# ── WUI-026: экраны «Решения» по макету Ledger ──────────────────────────


@pytest.mark.parametrize("page", ["adr", "adr/graph", "adr/shelves", "questions", "proposals"])
def test_decisions_tabs_with_counts(adr_client, page: str) -> None:  # type: ignore[no-untyped-def]
    """Вкладки раздела: Вопросы · ADR · Граф · Полки · Предложения, числа — на всех страницах."""
    client, entry = adr_client
    _shelf(client, entry, action="create", name="Storage")
    r = client.get(f"/p/{entry.name}/{page}")
    assert r.status_code == 200
    tabs = re.search(r'<nav class="tabs l-subnav"[^>]*>(.*?)</nav>', r.text, re.S)
    assert tabs is not None
    sub = tabs.group(1)
    order = [
        sub.index(f'href="/p/{entry.name}/{p}"')
        for p in ("questions", "adr", "adr/graph", "adr/shelves", "proposals")
    ]
    assert order == sorted(order)
    assert 'Вопросы <span class="l-tab-count">0</span>' in sub
    assert 'ADR <span class="l-tab-count">2</span>' in sub
    assert 'Полки <span class="l-tab-count">1</span>' in sub
    assert 'Предложения <span class="l-tab-count">0</span>' in sub
    # У графа числа нет: это вид того же реестра.
    assert re.search(r'href="/p/adr-demo/adr/graph"[^>]*>Граф</a>', sub)


def test_adr_list_header_keeps_one_primary(adr_client) -> None:  # type: ignore[no-untyped-def]
    """Граф и полки — вкладки, а не кнопки шапки; в шапке один primary."""
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr").text
    header = r.split('class="l-page-header"', 1)[1].split("</header>", 1)[0]
    assert "Архитектурные решения" in header
    assert header.count("l-btn-") == 1 and "l-btn-primary" in header
    assert "/adr/graph" not in header and "/adr/shelves" not in header


def test_adr_draft_page_banner_and_action_bar(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    r = client.get(f"/p/{entry.name}/adr/ADR-002").text
    assert '<div class="l-banner l-banner-warn" role="status">' in r
    assert "дату решения поставит сервис" in r
    bar = r.split('class="adr-decide-bar"', 1)[1].split("</article>", 1)[0]
    assert '<summary class="l-btn l-btn-primary">Принять</summary>' in bar
    assert f'action="/p/{entry.name}/adr/ADR-002/accept"' in bar
    assert f'action="/p/{entry.name}/adr/ADR-002/reject"' in bar
    assert 'href="#edit"' in bar
    # WUI-038: браузер не раскрывает <details> по хэшу — это делает скрипт страницы.
    assert '<details class="adr-action" id="edit">' in r
    assert "location.hash === '#edit'" in r and "edit.open = true" in r
    assert "mcp adr_update ADR-002 status=accepted · в CLI нет" in bar
    # Строки «Суть перед решением» — только где есть данные: альтернатив нет.
    props = r.split('class="adr-props"', 1)[1].split("</dl>", 1)[0]
    assert "<dt>Суть</dt>" in props and "<dt>Полнота</dt>" in props
    assert "<dt>Отвергнуто</dt>" not in props


def test_shelf_delete_confirmation_is_inline_banner(adr_client) -> None:  # type: ignore[no-untyped-def]
    client, entry = adr_client
    _shelf(client, entry, action="create", name="Storage")
    _shelf(client, entry, action="create", name="Empty")
    client.post(f"/p/{entry.name}/adr/ADR-001/topic", data={"topic": "Storage"})
    page = client.get(f"/p/{entry.name}/adr/shelves").text
    assert "confirm(" not in page
    form = page.split('id="delete-1"', 1)[1].split("</form>", 1)[0]
    assert '<div class="l-banner l-banner-warn"' in form
    assert '<input type="hidden" name="action" value="delete">' in page
    assert "пусто · в списке скрыта" in page  # «Empty» без ADR
    assert "Без темы" in page and "1 ADR · всегда последняя" in page
    assert "cod-doc adr topic move" in page


def test_ru_count_forms() -> None:
    from cod_doc.api.web.plural import ru_count

    forms = ("решение", "решения", "решений")
    assert [ru_count(n, *forms) for n in (0, 1, 2, 5, 11, 12, 21, 22, 111)] == [
        "0 решений",
        "1 решение",
        "2 решения",
        "5 решений",
        "11 решений",
        "12 решений",
        "21 решение",
        "22 решения",
        "111 решений",
    ]


def test_day_month_short_date() -> None:
    from cod_doc.api.web.dates import fmt_day_month

    today = date(2026, 12, 13)
    assert fmt_day_month(date(2026, 4, 5), today) == "5 апр"
    assert fmt_day_month("2026-09-06", today) == "6 сен"
    assert fmt_day_month(date(2025, 1, 31), today) == "31 янв 2025"
    assert fmt_day_month(None, today) == "—"
