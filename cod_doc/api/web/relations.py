"""Панель «Связи» (RFC 39 §3.7, REL-012): контекст для `_frag/relations.html`.

Читает единую ленту `relation_service.relations`, группирует по `label` и
подбирает ссылку на страницу другого конца. Запись идёт через
`POST /p/{slug}/relations` (`pages/relations.py`).

Строка панели — сущность с меткой вида (`ADR`, `задача`, …) и коротким
ключом; группа подписана человеческим названием связи, а код типа уходит в
подсказку. Разделы одного документа (упоминания в тексте — их бывает с
десяток) сводятся в одну строку документа со списком разделов.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict
from urllib.parse import SplitResult, urlsplit

from cod_doc.domain.ids import ProjectId
from cod_doc.services import doc_service, relation_service

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.services.relation_service import RelationView

_ROUTES = {
    "task": "tasks",
    "story": "stories",
    "adr": "adr",
    "scenario": "scenarios",
    "question": "questions",
    "document": "docs",
    "section": "docs",
}

#: Вид другого конца → метка в строке. Неизвестный вид показывается как есть.
KIND_LABELS = {
    "task": "задача",
    "story": "история",
    "criterion": "критерий",
    "document": "документ",
    "section": "раздел",
    "adr": "ADR",
    "question": "вопрос",
    "scenario": "сценарий",
    "plan": "план",
    "plan_section": "секция плана",
    "finding": "находка",
    "module": "модуль",
    "persona": "роль",
    "release": "релиз",
    "milestone": "веха",
    "code": "код",
    "url": "ссылка",
    "design": "макет",
    "commit": "коммит",
}

#: Имя связи со стороны этой сущности → заголовок группы. Код типа остаётся в
#: подсказке заголовка; тип проекта без перевода показывается кодом.
LABELS = {
    "relates_to": "Связано с",
    "depends_on": "Зависит от",
    "required_by": "Нужно для",
    "duplicates": "Дублирует",
    "duplicated_by": "Дублируется в",
    "splits_into": "Разбита на",
    "split_from": "Выделена из",
    "implemented_by": "Реализуется в",
    "implements": "Реализует",
    "specified_in": "Описано в",
    "specifies": "Описывает",
    "derived_from": "Выведена из",
    "derives": "Порождает",
    "designed_in": "Макет",
    "designs": "Рисует",
    "acted_by": "Исполнитель",
    "acts_in": "Исполняет",
    "concerns": "В интересах",
    "concerned_by": "Касается",
    "ships": "Выкатил",
    "shipped_in": "Выкачено в",
    "requires": "Обязательно",
    "required_for": "Обязательно для вехи",
    "includes": "Включает",
    "included_in": "Входит в веху",
    "owned_by": "Владелец",
    "owns": "Владеет",
    "verifies": "Проверяет",
    "verified_by": "Проверяется в",
    "exercised_by": "Задействует",
    "exercises": "Задействована в",
    "about": "О чём",
    "discussed_in": "Обсуждается в",
    "blocks": "Блокирует",
    "blocked_by": "Заблокировано",
    "addressed_by": "Адресован",
    "addresses": "Отвечает на",
    "resolved_by": "Закрыт",
    "resolves": "Закрывает",
    "invalidated_by": "Отменено в",
    "invalidates": "Отменяет",
    "discovered_by": "Найдено в",
    "discovers": "Нашла",
    "decided_in": "Принято в",
    "decides": "Решает",
    "amends": "Уточняет",
    "amended_by": "Уточняется в",
    "supersedes": "Заменяет",
    "superseded_by": "Заменено",
    "mentions": "Упоминает",
    "mentioned_in": "Упоминается в",
    "committed_in": "Коммиты",
}

#: Откуда ребро (`RelationView.source`) — в подсказку строки.
SOURCES = {
    "relation": "связь, записанная вручную",
    "dependency": "зависимость задач",
    "adr_relation": "связь ADR",
    "adr_supersedes": "замена ADR",
    "adr_task": "задача ADR",
    "story_link": "ссылка истории",
    "scenario_link": "ссылка сценария",
    "question_link": "ссылка вопроса",
    "prose": "упоминание в тексте",
    "commit": "коммит задачи",
}


def _split(url: str) -> SplitResult:
    try:
        return urlsplit(url)
    except ValueError:  # `http://[`: адрес не разбирается, страница падать не должна
        return urlsplit("")


def safe_url(url: str | None) -> str | None:
    """Адрес для ``href``: только http(s). Сервисы другого не пишут, но строка может
    прийти синком или из старых таблиц — ``javascript:`` стал бы XSS."""
    return url if url and _split(url).scheme.lower() in {"http", "https"} else None


def href(slug: str, ref: str) -> str:
    """Страница другого конца `kind:key`; пусто — у вида нет страницы (code, finding, …)."""
    kind, _, key = ref.partition(":")
    if kind in _ROUTES:
        return f"/p/{slug}/{_ROUTES[kind]}/{key}"
    if kind == "criterion":
        story, _, position = key.partition("#")
        return f"/p/{slug}/stories/{story}" + (f"#crit-{position}" if position else "")
    return safe_url(key) or "" if kind == "url" else ""


class _SectionRef(TypedDict):
    title: str
    href: str


class _Row(TypedDict):
    ref: str
    kind: str
    kind_label: str
    key: str
    title: str
    href: str
    external: bool
    source: str
    resolved: bool
    note: str | None
    sections: list[_SectionRef]


class _Group(TypedDict):
    label: str
    code: str
    count: int
    rows: list[_Row]


class _Panel(TypedDict):
    ref: str
    back: str
    groups: list[_Group]
    total: int
    types: list[str]


def _row(slug: str, view: RelationView) -> _Row:
    kind, _, key = view.other_ref.partition(":")
    title = view.other_title or ""
    if kind == "url":
        # hostname, не netloc: в netloc попал бы userinfo (`user:pass@`) из старой строки;
        # он же вырезается из адреса, который показывается вместо заголовка.
        parts = _split(key)
        host = parts.hostname or ""
        try:
            port = f":{parts.port}" if parts.port else ""
        except ValueError:  # порт вне 0–65535 или не число: страница не должна падать
            port = ""
        title = title or (parts._replace(netloc=host + port).geturl() if host else key)
        key = host or key
    return {
        "ref": view.other_ref,
        "kind": kind,
        "kind_label": KIND_LABELS.get(kind, kind),
        "key": key,
        "title": title if title != view.other_ref else "",
        "href": href(slug, view.other_ref),
        "external": kind == "url",
        "source": SOURCES.get(view.source, view.source),
        "resolved": view.resolved,
        "note": view.note,
        "sections": [],
    }


def _bundle_sections(
    session: Session,
    project_id: ProjectId,
    slug: str,
    rows: list[_Row],
    titles: dict[str, str] | None = None,
) -> list[_Row]:
    """Разделы одного документа — одна строка документа со ссылками на разделы.

    Строка встаёт на место первого раздела документа: порядок ленты сохраняется.
    `titles` — кэш заголовков `doc_key → title` на всю панель: документ из
    нескольких групп читается один раз.
    """
    out: list[_Row] = []
    docs: dict[str, _Row] = {}
    titles = {} if titles is None else titles
    for r in rows:
        if r["kind"] != "section":
            out.append(r)
            continue
        doc_key, _, anchor = r["key"].partition("#")
        doc = docs.get(doc_key)
        if doc is None:
            if doc_key not in titles:
                found = doc_service.get(session, project_id, doc_key)
                titles[doc_key] = found.title if found else ""
            doc = {
                **r,
                "ref": f"document:{doc_key}",
                "kind": "document",
                "kind_label": KIND_LABELS["document"],
                "key": doc_key,
                "title": titles[doc_key],
                "href": href(slug, f"document:{doc_key}"),
                "note": None,
                "sections": [],
            }
            docs[doc_key] = doc
            out.append(doc)
        doc["resolved"] = doc["resolved"] and r["resolved"]
        doc["sections"].append(
            {"title": r["title"] or anchor, "href": f"{doc['href']}#{anchor}" if anchor else ""}
        )
    return out


def relations_panel(session: Session, project_id: ProjectId, slug: str, ref: str) -> _Panel:
    """Контекст панели: группы по `label` и допустимые типы для формы «добавить»."""
    grouped: dict[str, list[_Row]] = {}
    for v in relation_service.relations(session, project_id=project_id, ref=ref):
        grouped.setdefault(v.label, []).append(_row(slug, v))
    groups: list[_Group] = []
    titles: dict[str, str] = {}
    for label, rows in grouped.items():
        bundled = _bundle_sections(session, project_id, slug, rows, titles)
        # Счётчик — видимые строки: разделы одного документа считаются одной.
        groups.append(
            {
                "label": LABELS.get(label, label),
                "code": label,
                "count": len(bundled),
                "rows": bundled,
            }
        )
    # Бэкенд-типы пишутся своими тулами (relate их пока отвергает) — в форму не попадают.
    writable = [
        i.type.name
        for i in relation_service.relation_types(
            session, project_id=project_id, from_kind=ref.partition(":")[0]
        )
        if i.type.backend == "relation" and not i.deprecated
    ]
    return {
        "ref": ref,
        "back": href(slug, ref),
        "groups": groups,
        "total": sum(g["count"] for g in groups),
        "types": writable,
    }
