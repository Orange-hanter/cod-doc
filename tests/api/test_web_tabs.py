"""WEB-041: shared `_layout/project_tabs.html` — single source for the tab strip.

Verifies:
- Live tabs render as `<a class="active|" href=...>` based on the `active` arg.
- All tabs come from `cod_doc/api/web/navigation.py::PROJECT_TABS` and are
  live links (WUI-006 dropped the unused "coming soon" placeholder state;
  `EXPECTED_DISABLED_TABS` stays empty).
- WUI-040: sections live in the topbar, the sub-tab row under it holds the
  current section's tabs only.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient

from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import Project as ProjectEntity
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.repositories import ProjectRepository

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def tabs_client(tmp_path: Path, migrate_db):
    repo = tmp_path / "tabs-demo"
    # WUI-040: вкладки раздела видны только на его странице — страницам
    # «Активности» нужна БД с проектом.
    (repo / ".cod-doc").mkdir(parents=True)
    db_path = repo / ".cod-doc" / "state.db"
    migrate_db(db_path)
    engine = make_engine(f"sqlite:///{db_path}")
    with transactional(make_session_factory(engine)) as session:
        ProjectRepository(session).add(
            ProjectEntity(slug="demo", title="Demo", root_path=str(repo), config={})
        )
    engine.dispose()
    entry = ProjectEntry(name="demo", path=str(repo))
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://x")
    cfg.add_project(entry)

    import cod_doc.api.deps as deps

    deps.set_config(cfg)

    Project(entry).init()

    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        yield client, entry


def _extract_tabs_block(html: str) -> str:
    # WUI-040: строка вкладок раздела — `tabs l-subnav` с aria-label раздела.
    m = re.search(r'<nav class="tabs[^"]*"[^>]*>(.*?)</nav>', html, re.DOTALL)
    assert m is not None, "no <nav class='tabs'> block on page"
    return m.group(1)


def test_overview_tab_active_others_live_or_disabled(tabs_client) -> None:
    """Each live tab → <a> in the sub-tab row of its section's page."""
    from cod_doc.api.web.navigation import TAB_GROUPS
    from tests.api.conftest import EXPECTED_DISABLED_TABS, EXPECTED_LIVE_TABS

    client, entry = tabs_client
    r = client.get(f"/p/{entry.name}")
    assert r.status_code == 200
    block = _extract_tabs_block(r.text)
    # Overview is the active anchor (special-case the slug-less path)
    assert re.search(r'<a[^>]*class="active"[^>]*href="/p/demo"[^>]*>Обзор</a>', block)
    # WUI-040: строка — вкладки одного раздела; живая вкладка — в строке своего раздела.
    for live in EXPECTED_LIVE_TABS:
        if live == "overview":
            continue
        group = next(g for g in TAB_GROUPS if live in g.tabs)
        first = "" if group.tabs[0] == "overview" else f"/{group.tabs[0]}"
        page = client.get(f"/p/{entry.name}{first}")
        assert page.status_code == 200, live
        assert f'href="/p/demo/{live}"' in _extract_tabs_block(page.text), (
            f"live tab '{live}' missing"
        )
    if EXPECTED_DISABLED_TABS:
        assert 'class="tab-disabled"' in block
        assert "coming soon" in block
        for disabled in EXPECTED_DISABLED_TABS:
            assert f'href="/p/demo/{disabled}"' not in block
            assert f">{disabled.capitalize()}</span>" in block


def test_docs_list_tab_marks_docs_active(tabs_client) -> None:
    client, entry = tabs_client
    r = client.get(f"/p/{entry.name}/docs")
    assert r.status_code == 200
    block = _extract_tabs_block(r.text)
    assert re.search(r'<a[^>]*class="active"[^>]*href="/p/demo/docs"', block)


def test_tasks_list_tab_marks_tasks_active(tabs_client) -> None:
    client, entry = tabs_client
    r = client.get(f"/p/{entry.name}/tasks")
    assert r.status_code == 200
    block = _extract_tabs_block(r.text)
    assert re.search(r'<a[^>]*class="active"[^>]*href="/p/demo/tasks"', block)


def test_disabled_tabs_have_no_href(tabs_client) -> None:
    """Regression: WEB-041 must NOT emit broken `href` for disabled tabs."""
    from tests.api.conftest import EXPECTED_DISABLED_TABS

    client, entry = tabs_client
    r = client.get(f"/p/{entry.name}")
    assert r.status_code == 200
    block = _extract_tabs_block(r.text)
    for disabled in EXPECTED_DISABLED_TABS:
        assert f'href="/p/demo/{disabled}"' not in block, (
            f"disabled tab '{disabled}' must not emit a href"
        )


# ── WUI-008: разделы проекта (Ledger) ───────────────────────────────────


def test_every_tab_belongs_to_exactly_one_group() -> None:
    """Вкладка вне групп пропала бы из полосы; в двух группах — двоилась бы."""
    from cod_doc.api.web.navigation import PROJECT_TABS, TAB_GROUPS

    grouped = [key for group in TAB_GROUPS for key in group.tabs]
    assert sorted(grouped) == sorted(t.key for t in PROJECT_TABS)
    assert len(grouped) == len(set(grouped))


def _topbar(html: str) -> str:
    return html.split('<header class="topbar">', 1)[1].split("</header>", 1)[0]


def _topbar_sections(html: str) -> list[tuple[str, bool]]:
    """(подпись, текущий ли) разделов проекта в верхней панели."""
    nav = re.search(r'<nav aria-label="Разделы проекта">(.*?)</nav>', _topbar(html), re.S)
    assert nav is not None, "no project sections in the topbar"
    return [
        (label, "aria-current" in attrs)
        for attrs, label in re.findall(r"<a([^>]*)>([^<]+)</a>", nav.group(1))
    ]


def test_current_group_holds_the_active_tab(tabs_client) -> None:
    """WUI-040: шесть разделов — в верхней панели по-русски, текущий — aria-current."""
    client, entry = tabs_client
    r = client.get(f"/p/{entry.name}/docs")
    assert _topbar_sections(r.text) == [
        ("Обзор", False),
        ("Документы", True),
        ("Задачи", False),
        ("Планы", False),
        ("Решения", False),
        ("Активность", False),
    ]
    assert [current for _, current in _topbar_sections(client.get("/p/demo/revisions").text)] == [
        False,
        False,
        False,
        False,
        False,
        True,
    ]


def test_single_sub_tab_row_in_russian(tabs_client) -> None:
    """Второй строки разделов нет: под панелью одна строка — вкладки текущего раздела."""
    client, entry = tabs_client
    for path, labels in (
        ("", ["Обзор", "Агент", "Метрики", "Расходы"]),
        ("/docs", ["Документы", "Сценарии", "Ссылки в код", "Поиск"]),
        ("/tasks", ["Задачи", "Истории", "Проверка"]),
        ("/activity", ["Лента", "Ревизии", "Коммиты", "Рутины"]),
    ):
        html = client.get(f"/p/{entry.name}{path}").text
        assert html.count('<nav class="tabs') == 1, path
        assert "tabs-group" not in html
        assert html.index("</header>") < html.index('<nav class="tabs') < html.index("<main")
        assert re.findall(r"<a[^>]*>([^<]+)</a>", _extract_tabs_block(html)) == labels


def test_project_switcher_lists_registry_and_global_pages(tabs_client) -> None:
    client, entry = tabs_client
    bar = _topbar(client.get(f"/p/{entry.name}/tasks").text)
    switcher = re.search(r'<details class="l-switcher">(.*?)</details>', bar, re.S)
    assert switcher is not None
    assert re.search(r"<summary>demo<svg", switcher.group(1))
    assert '<a href="/p/demo" aria-current="page">demo</a>' in switcher.group(1)
    for href, label in (
        ("/", "Все проекты"),
        ("/standards", "Стандарты"),
        ("/settings", "Настройки"),
    ):
        assert f'<a href="{href}">{label}</a>' in switcher.group(1)
    assert ">Projects<" not in bar


@pytest.mark.parametrize("path", ["/", "/settings", "/standards"])
def test_global_pages_show_russian_links(tabs_client, path: str) -> None:
    client, _ = tabs_client
    r = client.get(path)
    assert r.status_code == 200
    bar = _topbar(r.text)
    links = re.findall(r'<a href="(/[a-z]*)"[^>]*>([^<]+)</a>', bar)
    assert links[:3] == [("/", "Проекты"), ("/standards", "Стандарты"), ("/settings", "Настройки")]
    assert "l-switcher" not in bar
    assert "Документ, задача, якорь…" in bar
    assert '<nav class="tabs' not in r.text
