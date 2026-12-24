"""Адреса веб-UI, которые нужны больше чем одной странице (WUI-006).

Разделы проекта рисует верхняя панель ``base.html``, вкладки текущего
раздела — ``_layout/project_tabs.html``, а палитра поиска (``pages/palette.py``)
предлагает те же вкладки как переходы. Один список на всех — иначе новая
вкладка появилась бы в полосе и потерялась в палитре.
То же с адресами хитов поиска: их строят и страница ``/search``, и палитра.
"""

from __future__ import annotations

from typing import Final, NamedTuple

from cod_doc.api.deps import get_config


class ProjectTab(NamedTuple):
    key: str
    label: str
    #: Хвост адреса после ``/p/<slug>``; пустой — обзор проекта.
    suffix: str


PROJECT_TABS: Final[tuple[ProjectTab, ...]] = (
    ProjectTab("overview", "Обзор", ""),
    ProjectTab("run", "Агент", "/run"),
    ProjectTab("docs", "Документы", "/docs"),
    ProjectTab("tasks", "Задачи", "/tasks"),
    ProjectTab("stories", "Истории", "/stories"),
    ProjectTab("verification", "Проверка", "/verification"),
    ProjectTab("plans", "Планы", "/plans"),
    ProjectTab("roadmap", "Дорожная карта", "/roadmap"),
    ProjectTab("adr", "ADR", "/adr"),
    ProjectTab("adr_graph", "Граф", "/adr/graph"),
    ProjectTab("adr_shelves", "Полки", "/adr/shelves"),
    ProjectTab("scenarios", "Сценарии", "/scenarios"),
    ProjectTab("questions", "Вопросы", "/questions"),
    ProjectTab("proposals", "Предложения", "/proposals"),
    ProjectTab("metrics", "Метрики", "/metrics"),
    ProjectTab("commits", "Коммиты", "/commits"),
    ProjectTab("code_refs", "Ссылки в код", "/code-refs"),
    ProjectTab("search", "Поиск", "/search"),
    ProjectTab("routines", "Рутины", "/routines"),
    ProjectTab("costs", "Расходы", "/costs"),
    ProjectTab("revisions", "Ревизии", "/revisions"),
    ProjectTab("activity", "Лента", "/activity"),
)


def project_tabs(slug: str) -> list[tuple[str, str, str]]:
    """``(key, label, href)`` вкладок проекта ``slug`` в порядке полосы."""
    return [(t.key, t.label, f"/p/{slug}{t.suffix}") for t in PROJECT_TABS]


class TabGroup(NamedTuple):
    key: str
    label: str
    #: Ключи вкладок группы из ``PROJECT_TABS``, в порядке показа.
    tabs: tuple[str, ...]


#: Разделы проекта (редизайн Ledger, WUI-008): 18 вкладок в одну полосу
#: переносились в два-три ряда, и активную приходилось искать глазами. Разделы
#: стоят в верхней панели (WUI-040, макет R/Nav/Top Bar), под ней — одна строка
#: вкладок текущего раздела. Каждая вкладка обязана войти ровно в одну
#: группу — стережёт tests/api/test_web_tabs.py.
TAB_GROUPS: Final[tuple[TabGroup, ...]] = (
    TabGroup("overview", "Обзор", ("overview", "run", "metrics", "costs")),
    TabGroup("docs", "Документы", ("docs", "scenarios", "code_refs", "search")),
    TabGroup("work", "Задачи", ("tasks", "stories", "verification")),
    TabGroup("plans", "Планы", ("plans", "roadmap")),
    # WUI-026: порядок и подписи — по макету «Решения»; граф и полки — вкладки,
    # а не кнопки в шапке списка ADR.
    TabGroup(
        "decisions",
        "Решения",
        ("questions", "adr", "adr_graph", "adr_shelves", "proposals"),
    ),
    TabGroup("activity", "Активность", ("activity", "revisions", "commits", "routines")),
)


class TabGroupView(NamedTuple):
    key: str
    label: str
    #: Адрес первой вкладки группы — куда ведёт клик по разделу.
    href: str
    current: bool
    tabs: list[tuple[str, str, str]]


def project_tab_groups(slug: str, active: str) -> list[TabGroupView]:
    """Разделы проекта для полосы вкладок; ``current`` — у раздела вкладки ``active``."""
    by_key = {key: (key, label, href) for key, label, href in project_tabs(slug)}
    return [
        TabGroupView(
            key=group.key,
            label=group.label,
            href=by_key[group.tabs[0]][2],
            current=active in group.tabs,
            tabs=[by_key[key] for key in group.tabs],
        )
        for group in TAB_GROUPS
    ]


def project_names() -> list[str]:
    """Слаги проектов реестра — меню переключателя проекта в верхней панели."""
    return [entry.name for entry in get_config().list_projects()]


#: Страница сущности по виду хита FTS. У находки (`finding`) своей страницы
#: нет — хит без ссылки.
_ENTITY_PATH: Final[dict[str, str]] = {
    "task": "tasks",
    "doc": "docs",
    "story": "stories",
    "adr": "adr",
    "question": "questions",
    "assist": "assist",
}


def hit_url(slug: str, kind: str, ref: str) -> str | None:
    """Адрес хита поиска или ``None``, если у вида нет страницы."""
    section = _ENTITY_PATH.get(kind)
    return f"/p/{slug}/{section}/{ref}" if section else None
