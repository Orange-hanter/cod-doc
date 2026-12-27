"""Document list / show / markdown import endpoints."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from cod_doc.api.deps import (
    ProjectDb,
    get_config,
    get_project,
    try_open_project_db,
)
from cod_doc.api.web.assist_ui import (
    SCREEN_DOC_GENERATE,
    SCREEN_DOC_NEW,
    SCREEN_DOCS_IMPORT,
    SCREEN_DOCS_LIST,
    assist_target,
)
from cod_doc.api.web.assist_view import page_action, subject_sessions
from cod_doc.api.web.back_nav import back_nav, entity_labels
from cod_doc.api.web.errors import ValidationWebError, set_flash_cookie
from cod_doc.api.web.markdown import render_markdown
from cod_doc.api.web.peek import is_peek, peek_not_found
from cod_doc.api.web.relations import relations_panel
from cod_doc.api.web.sorting import SortKey, SortSpec, SortState, natural_key, sort_state
from cod_doc.api.web.templates_env import DOCUMENT_TYPES, templates
from cod_doc.domain.entities import (
    DocNode,
    DocumentStatus,
    DocumentType,
    EntityKind,
    QuestionLinkKind,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.services import doc_privacy, link_service, question_service
from cod_doc.services import doc_service as docs
from cod_doc.services import doc_tree_service as doc_tree
from cod_doc.services import import_service as imports
from cod_doc.services import revision_service as revisions
from cod_doc.services.import_service import CoercedPayload, import_or_update_markdown, scan_folder

from ._helpers import closed_note

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from cod_doc.domain.entities import Section
    from cod_doc.services.import_service import CoercedField

router = APIRouter()


@router.post("/p/{slug}/docs-accept", response_class=HTMLResponse)
async def doc_accept(
    request: Request,
    slug: str,
    db: ProjectDb,
) -> Response:
    """COD-052: promote a Document's status to ACTIVE (the 'accept' transition).

    Form fields: ``doc_key`` (required), ``new_status`` (optional, defaults to
    'active'; can also send 'review'/'deprecated' to demote).
    """
    proj = get_project(slug)
    session, project_db_id = db
    form = await request.form()
    doc_key = str(form.get("doc_key") or "").strip()
    if not doc_key:
        raise HTTPException(400, "doc_key is required")
    target = str(form.get("new_status") or "active").strip().lower()
    try:
        new_status = DocumentStatus(target)
    except ValueError as exc:
        raise HTTPException(400, f"Unknown status: {target}") from exc

    doc = docs.get(session, project_db_id, doc_key)
    if doc is None or doc.row_id is None:
        raise HTTPException(404, f"Документ не найден: {doc_key}")
    docs.update_status(
        session,
        project_id=project_db_id,
        document_id=doc.row_id,
        new_status=new_status,
        author="human:web",
        reason="accept" if new_status == DocumentStatus.ACTIVE else "status",
    )
    session.commit()
    return RedirectResponse(url=f"/p/{proj.entry.name}/docs/{doc_key}", status_code=303)


class FileWarning(CoercedPayload):
    path: str


class DocRow(TypedDict):
    doc_key: str
    title: str
    type: str
    status: str
    owner: str
    last_updated: datetime | None
    node: str | None
    path: str
    links_in: int
    links_out: int
    drift: bool


class RailItem(TypedDict):
    key: str
    title: str
    count: int
    intent: str | None
    is_inbox: bool
    under_filled: bool


class SourceDoc(TypedDict):
    doc_key: str
    title: str
    type: str
    preselected: bool


class CommentView(TypedDict):
    row_id: int
    section_id: int | None
    anchor: str | None
    quote: str
    body: str
    author: str
    status: str
    created: datetime


class SectionView(TypedDict):
    anchor: str
    heading: str
    level: int
    row_id: int | None
    body: str
    html: str
    head_rev: str | None
    #: Дописывает ``_doc_comments``; в шторке их нет.
    comments: NotRequired[list[CommentView]]
    open_comments: NotRequired[int]


class SuggestionHit(TypedDict):
    row_id: int
    to_doc_key: str
    score: float


class SectionSuggestions(TypedDict):
    section_id: int
    section_heading: str
    suggestions: list[SuggestionHit]


class OutgoingLink(TypedDict):
    to_doc_key: str | None
    raw: str
    from_section: str
    resolved: bool
    broken_reason: str | None


class SectionRef(TypedDict):
    heading: str
    anchor: str


class IncomingGroup(TypedDict):
    doc_key: str
    title: str
    sections: list[SectionRef]


#: Измерения строки, по которым группирует рельс.
type RailDimension = Literal["node", "path", "type", "status"]

#: Чем рельс группирует корпус. ``node`` — разделы дерева (ADO-116), остальные
#: три — производные измерения самого документа. Одна ручка вместо прежней
#: пары «tree | flat»: отсутствие выбранной группы и есть плоский список.
_GROUP_MODES: tuple[RailDimension, ...] = ("node", "path", "type", "status")

#: Ключ рельса для документов, у которых измерения нет вовсе (нет каталога,
#: нет раздела). Не пересекается с ключом раздела: те — `[a-z0-9-]`.
_UNGROUPED = "_none"


def _rail_items(documents: list[DocRow], group: RailDimension) -> list[RailItem]:
    """Пункты рельса для производных измерений (path / type / status).

    Разделы дерева собираются отдельно — у них есть хранимые название, порядок
    и намерение, которых у каталога или типа нет.
    """
    buckets: dict[str, int] = {}
    for doc in documents:
        buckets[doc[group] or _UNGROUPED] = buckets.get(doc[group] or _UNGROUPED, 0) + 1
    return [
        {
            "key": key,
            "title": "(без каталога)" if key == _UNGROUPED and group == "path" else key,
            "count": buckets[key],
            "intent": "",
            "is_inbox": False,
            "under_filled": False,
        }
        for key in sorted(buckets, key=lambda k: (k == _UNGROUPED, k))
    ]


def _top_folder(doc_key: str) -> str:
    """Верхний каталог ключа; для корневого документа — ``_UNGROUPED``.

    Рельс по пути намеренно одноуровневый. Полная вложенность — то, что делал
    прежний ``_group_by_folder``: на корпусе cod-doc она давала 14 папок
    `cod_doc/skills/*` с одним файлом внутри каждой, то есть три уровня клика
    ради одной строки.
    """
    head, sep, _ = doc_key.partition("/")
    return head if sep else _UNGROUPED


# WUI-006: колонки таблицы документов. Дефолт — ключ, как отдаёт репозиторий.
DOC_SORT = SortSpec(
    keys={
        "key": SortKey("key", lambda d: natural_key(d["doc_key"])),
        "title": SortKey("title", lambda d: (d["title"] or "").casefold()),
        "node": SortKey("node", lambda d: d["node"]),
        "type": SortKey("type", lambda d: d["type"]),
        "status": SortKey("status", lambda d: d["status"]),
        "links": SortKey(
            "links", lambda d: (d["links_in"] + d["links_out"], d["links_in"]), desc_first=True
        ),
        "updated": SortKey("updated", lambda d: d["last_updated"], desc_first=True),
    },
    default="key",
    tiebreak=lambda d: natural_key(d["doc_key"]),
)


def _docs_screen_context(
    slug: str,
    *,
    sort: SortState,
    q: str,
    type_filter: str,
    status_filter: str,
    node: str,
    group: str,
    with_drift: bool,
    with_crumbs: bool,
) -> dict[str, object]:
    """Данные экрана документации. Общие для страницы и для htmx-фрагмента.

    ``with_drift`` — единственное различие между двумя вызовами, и оно стоит
    почти всего времени: замер на корпусе из 170 документов — список 2.4 мс,
    счётчики ссылок 0.8 мс, разделы 0.4 мс, обход дрейфа 185 мс. Поэтому
    страница рисуется без него, а метки приезжают вторым запросом.

    ``with_crumbs`` — считать ли крошку выбранного раздела: htmx-фрагмент
    её не рендерит и не должен платить за обход дерева.
    """
    proj = get_project(slug)
    group_by: RailDimension = next((m for m in _GROUP_MODES if m == group.strip()), "node")
    selected = node.strip()

    documents: list[DocRow] = []
    nodes: list[RailItem] = []
    crumb_nodes: list[dict[str, str]] = []
    stats: dict[str, int | None] = {"total": 0, "unplaced": 0, "drift": None}
    tree_seeded = False
    db_available = False

    with try_open_project_db(slug) as (session, project_db_id):
        if session is not None and project_db_id is not None:
            db_available = True
            all_nodes = doc_tree.list_nodes(session, project_db_id)
            node_keys = {n.row_id: n.node_key for n in all_nodes if n.row_id is not None}
            if with_crumbs and group_by == "node" and selected and selected != _UNGROUPED:
                crumb_nodes = _crumb_dicts(doc_tree.node_ancestors(all_nodes, selected))
            link_counts = link_service.counts_for_project(session, project_db_id)
            drifting = (
                _drifting_doc_keys(session, project_db_id, proj.entry.root) if with_drift else set()
            )

            for d in docs.list_for_project(session, project_db_id):
                documents.append(
                    {
                        "doc_key": d.doc_key,
                        "title": d.title,
                        "type": str(d.type),
                        "status": str(d.status),
                        "owner": d.owner or "",
                        "last_updated": d.last_updated,
                        "node": node_keys.get(d.node_id) if d.node_id is not None else None,
                        "path": _top_folder(d.doc_key),
                        "links_in": link_counts.incoming.get(d.doc_key, 0),
                        "links_out": (
                            link_counts.outgoing.get(d.row_id, 0) if d.row_id is not None else 0
                        ),
                        "drift": d.doc_key in drifting,
                    }
                )

            if with_drift:
                stats["drift"] = len(drifting)
            for stat in doc_tree.node_stats(session, project_db_id):
                tree_seeded = True
                nodes.append(
                    {
                        "key": stat.node.node_key,
                        "title": stat.node.title,
                        "intent": stat.node.intent,
                        "count": stat.doc_count,
                        "is_inbox": stat.node.is_inbox,
                        "under_filled": stat.under_filled,
                    }
                )
            stats["unplaced"] = doc_tree.unplaced_count(session, project_db_id)

    stats["total"] = len(documents)

    # Filter (server-side) before grouping.
    # status="" (default) hides deprecated docs — most projects accumulate stale
    # deprecated entries that just create noise. Specific values isolate to a
    # single status; "all" disables the filter entirely.
    q_lower = q.strip().lower()

    def _status_visible(d_status: str) -> bool:
        if status_filter in {"", "live"}:
            return d_status != "deprecated"
        if status_filter == "all":
            return True
        return d_status == status_filter

    filtered = [
        d
        for d in documents
        if (
            (not q_lower or q_lower in d["doc_key"].lower() or q_lower in d["title"].lower())
            and (not type_filter or d["type"] == type_filter)
            and _status_visible(d["status"])
        )
    ]

    # Рельс считается по отфильтрованному корпусу: иначе счётчик обещает
    # документы, которых в таблице под текущим фильтром уже нет.
    if group_by == "node":
        visible = {d["node"] for d in filtered}
        rail = [
            RailItem(
                key=n["key"],
                title=n["title"],
                intent=n["intent"],
                is_inbox=n["is_inbox"],
                under_filled=n["under_filled"],
                count=(
                    sum(1 for d in filtered if d["node"] is None)
                    if n["is_inbox"]
                    else _count_in(filtered, "node", n["key"])
                ),
            )
            for n in nodes
            if n["is_inbox"] or n["key"] in visible or not q_lower
        ]
    else:
        rail = _rail_items(filtered, group_by)

    inbox_key = next((n["key"] for n in nodes if n["is_inbox"]), None)
    # «Все документы» — такой же пункт рельса, как остальные, и обязан жить по
    # тому же правилу. Он брал `stats.total`, то есть весь корпус мимо фильтра:
    # при активном Live рельс показывал 170 над суммой каталогов в 169.
    # `stats.total` остаётся корпусным — он питает карточку «Документов».
    rail_total = len(filtered)
    shown = _select_rail_bucket(filtered, group_by, selected, inbox_key) if selected else filtered
    shown = sort.apply(shown)

    return {
        "project": {"name": proj.entry.name},
        "documents": shown,
        "sort": sort,
        "rail": rail,
        "rail_total": rail_total,
        "group_by": group_by,
        "group_modes": _GROUP_MODES,
        "selected": selected,
        "selected_title": _selected_title(rail, selected),
        # Крошка выбранного раздела: цепочка от корня дерева до него. Без неё
        # экран при `?group=node&node=…` не показывал, где в дереве ты стоишь.
        "crumb_nodes": crumb_nodes,
        "nodes": nodes,
        # Чип раздела в таблице показывает человеческое название, а не ключ:
        # ключ — это адрес для `?node=`, а не подпись.
        "node_titles": {n["key"]: n["title"] for n in nodes},
        # Один адрес Инбокса на весь экран: и чип в строке, и карточка в
        # шапке, и пункт рельса ведут по нему же.
        "inbox_key": inbox_key,
        "tree_seeded": tree_seeded,
        "stats": stats,
        "db_available": db_available,
        "filters": {"q": q, "type": type_filter, "status": status_filter},
        "counts": {
            "total": len(documents),
            "live": sum(1 for d in documents if d["status"] != "deprecated"),
            "active": sum(1 for d in documents if d["status"] == "active"),
            "draft": sum(1 for d in documents if d["status"] == "draft"),
            "review": sum(1 for d in documents if d["status"] == "review"),
            "deprecated": sum(1 for d in documents if d["status"] == "deprecated"),
        },
        "doc_status_options": [
            "draft",
            "review",
            "active",
            "authoritative",
            "resolved",
            "done",
            "deprecated",
        ],
    }


@router.get("/p/{slug}/docs", response_class=HTMLResponse)
def docs_list(
    request: Request,
    slug: str,
    q: str = "",
    type: str = "",
    status: str = "",
    node: str = "",
    group: str = "",
    view: str = "",
) -> HTMLResponse:
    """Список документов: рельс измерения слева, одна таблица справа.

    ``group`` выбирает, чем рельс делит корпус; ``node`` — выбранный пункт
    рельса. Прежняя пара ``?view=tree|flat`` осталась входом и не ломает старые
    ссылки: плоский список — это рельс без выбранного пункта.

    Дрейф здесь не считается: он стоит 185 мс из 190 (см.
    ``_docs_screen_context``), и таблица не должна его ждать. Метки приезжают
    htmx-запросом на ``…/docs/drift-marks``.
    """
    context = _docs_screen_context(
        slug,
        sort=sort_state(request, DOC_SORT, path=f"/p/{slug}/docs"),
        q=q,
        type_filter=type.strip(),
        status_filter=status.strip(),
        node=node,
        group=group,
        with_drift=False,
        with_crumbs=True,
    )
    context["drift_ready"] = False
    context["assist_target"] = assist_target(screen=SCREEN_DOCS_LIST)
    return templates.TemplateResponse(request, "project/docs_list.html", context)


@router.get("/p/{slug}/docs/drift-marks", response_class=HTMLResponse)
def docs_drift_marks(
    request: Request,
    slug: str,
    q: str = "",
    type: str = "",
    status: str = "",
    node: str = "",
    group: str = "",
) -> HTMLResponse:
    """htmx: та же таблица, но уже с метками дрейфа.

    Отдельный роут, а не ленивая колонка на каждую строку: одна пересборка
    таблицы дешевле 170 запросов, а первый экран из-за неё не ждёт обхода
    файлов.
    """
    context = _docs_screen_context(
        slug,
        sort=sort_state(request, DOC_SORT, path=f"/p/{slug}/docs"),
        q=q,
        type_filter=type.strip(),
        status_filter=status.strip(),
        node=node,
        group=group,
        with_drift=True,
        # Фрагмент таблицы крошек не рендерит — не считаем их зря.
        with_crumbs=False,
    )
    context["drift_ready"] = True
    return templates.TemplateResponse(request, "_frag/docs_table.html", context)


def _count_in(documents: list[DocRow], field: RailDimension, key: str) -> int:
    return sum(1 for d in documents if d[field] == key)


def _crumb_dicts(nodes: Sequence[DocNode]) -> list[dict[str, str]]:
    """Разделы в форму крошки шаблона: ключ для адреса, название для подписи."""
    return [{"key": n.node_key, "title": n.title} for n in nodes]


def _select_rail_bucket(
    documents: list[DocRow], group: RailDimension, selected: str, inbox_key: str | None
) -> list[DocRow]:
    """Документы выбранного пункта рельса.

    Инбокс адресуется своим ``node_key``, как любой другой раздел, но его
    содержимое — это ``node is None``: «не разложен» остаётся одним состоянием
    (см. ``doc_tree_service.node_stats``). Второй адрес для того же набора
    развёл бы подсветку рельса и заголовок списка.
    """
    if group == "node":
        if selected in {_UNGROUPED, inbox_key}:
            return [d for d in documents if d["node"] is None]
        return [d for d in documents if d["node"] == selected]
    if selected == _UNGROUPED:
        return [d for d in documents if not d[group]]
    return [d for d in documents if d[group] == selected]


def _selected_title(rail: list[RailItem], selected: str) -> str:
    for item in rail:
        if item["key"] == selected:
            return str(item["title"])
    return selected


def _drifting_doc_keys(session: Session, project_id: ProjectId, root: Path) -> set[str]:
    """Ключи документов, чья markdown-проекция разошлась с БД.

    Считается тем же вызовом, что и карточка дрейфа на обзоре проекта, —
    отдельная эвристика здесь разошлась бы с ней на первом же расхождении.
    Ошибку обхода глушим: дрейф — это колонка-подсказка, а не причина уронить
    весь список (репозиторий может быть недоступен, например в hub-режиме).
    """
    from cod_doc.services import projection_service

    try:
        report = projection_service.detect_project_drift(session, project_id, root_path=root)
    except OSError, ValueError:
        return set()
    return {item.doc_key for item in report.issues}


# ── COD-078: New blank doc ─────────────────────────────────────────────

# ADO-015: derived from the enum, never re-typed — a hand-kept copy is how the
# form ended up unable to offer `capability` / `audit-report` at all. The head
# of the list is the authoring order the form used to have; the rest follows
# the enum so a new type shows up in the picker for free.
_TYPE_ORDER_HEAD = (
    "module-spec",
    "guide",
    "architecture",
    "vision",
    "standard",
    "execution-plan",
    "decision",
    "open-question",
)
_DOCUMENT_TYPES = [t for t in _TYPE_ORDER_HEAD if t in set(DOCUMENT_TYPES)] + [
    t for t in DOCUMENT_TYPES if t not in _TYPE_ORDER_HEAD
]
_SOURCE_QUERY = Query(default=None)


@router.get("/p/{slug}/docs/new", response_class=HTMLResponse)
def doc_new_form(
    request: Request,
    slug: str,
    db: ProjectDb,
    description: str = Query(""),
    type: str = Query(""),
) -> HTMLResponse:
    proj = get_project(slug)
    return templates.TemplateResponse(
        request,
        "project/doc_new.html",
        {
            "assist_target": assist_target(screen=SCREEN_DOC_NEW),
            "project": {"name": proj.entry.name},
            "document_types": _DOCUMENT_TYPES,
            "doc_status_options": [
                "draft",
                "review",
                "active",
                "authoritative",
                "resolved",
                "done",
                "deprecated",
            ],
            "sensitivity_options": ["public", "internal", "confidential", "restricted"],
            "prefill_description": description,
            "prefill_type": type,
        },
    )


@router.post("/p/{slug}/docs/suggest", response_class=JSONResponse)
def doc_suggest(
    request: Request,
    slug: str,
    description: str = Form(...),
) -> JSONResponse:
    """AI-powered meta suggestion: infer title/doc_key/type/preamble from a description."""
    from cod_doc.api.deps import get_config
    from cod_doc.services.ai_text import AIBackendError, suggest_doc_meta

    cfg = get_config()
    try:
        suggestion = suggest_doc_meta(description, cfg=cfg)
    except AIBackendError as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    return JSONResponse(
        {
            "title": suggestion.title,
            "doc_key": suggestion.doc_key,
            "type": suggestion.type,
            "preamble": suggestion.preamble,
        }
    )


@router.post("/p/{slug}/docs/new", response_class=HTMLResponse)
def doc_new_submit(
    request: Request,
    slug: str,
    db: ProjectDb,
    doc_key: str = Form(...),
    title: str = Form(...),
    type: str = Form("module-spec"),
    status: str = Form("draft"),
    sensitivity: str = Form("internal"),
    owner: str = Form(""),
    preamble: str = Form(""),
) -> Response:
    proj = get_project(slug)
    session, project_db_id = db

    doc_key = doc_key.strip()
    title = title.strip()
    if not doc_key:
        raise ValidationWebError("doc_key обязателен")
    if not title:
        raise ValidationWebError("title обязателен")

    try:
        doc_type = DocumentType(type)
    except ValueError as exc:
        raise ValidationWebError(f"Неизвестный type: {type}") from exc
    try:
        from cod_doc.domain.entities import DocumentStatus, Sensitivity

        doc_status = DocumentStatus(status)
        sens = Sensitivity(sensitivity)
    except ValueError as exc:
        raise ValidationWebError(f"Неизвестный status/sensitivity: {exc}") from exc

    try:
        docs.create(
            session,
            project_id=project_db_id,
            doc_key=doc_key,
            type=doc_type,
            status=doc_status,
            title=title,
            author="human:web",
            sensitivity=sens,
            owner=owner.strip() or None,
            preamble=preamble,
            reason="web:new",
        )
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise ValidationWebError(f"Документ с таким doc_key уже существует: {doc_key}") from exc
    except ValueError as exc:
        session.rollback()
        raise ValidationWebError(str(exc)) from exc
    return RedirectResponse(url=f"/p/{proj.entry.name}/docs/{doc_key}", status_code=303)


# ── COD-078: AI-generate from existing docs ────────────────────────────


@router.get("/p/{slug}/docs/generate", response_class=HTMLResponse)
def doc_generate_form(
    request: Request,
    slug: str,
    db: ProjectDb,
    intent: str = Query(""),
    type: str = Query(""),
    source: list[str] | None = _SOURCE_QUERY,
) -> HTMLResponse:
    proj = get_project(slug)
    session, project_db_id = db
    sources: list[SourceDoc] = []
    for d in docs.list_for_project(session, project_db_id):
        sources.append(
            {
                "doc_key": d.doc_key,
                "title": d.title,
                "type": str(d.type),
                "preselected": d.doc_key in (source or []),
            }
        )
    return templates.TemplateResponse(
        request,
        "project/doc_generate.html",
        {
            "assist_target": assist_target(screen=SCREEN_DOC_GENERATE),
            "project": {"name": proj.entry.name},
            "sources": sources,
            "document_types": _DOCUMENT_TYPES,
            "prefill_intent": intent,
            "prefill_type": type,
        },
    )


@router.post("/p/{slug}/docs/generate", response_class=HTMLResponse)
async def doc_generate_preview(
    request: Request,
    slug: str,
    db: ProjectDb,
) -> Response:
    """Run the AI generator over the selected source docs; return a preview
    fragment with a save form. The DB isn't touched until /generate/save."""
    proj = get_project(slug)
    session, project_db_id = db
    cfg = get_config()
    form = await request.form()
    intent = str(form.get("intent") or "").strip()
    target_type = str(form.get("type") or "module-spec").strip()
    selected_keys = [str(k) for k in form.getlist("source")]

    policy = doc_privacy.policy_for(session, project_db_id, cfg)
    sources_text: list[tuple[str, str]] = []
    closed: dict[str, doc_privacy.DocRefusal] = {}
    for key in selected_keys:
        doc = docs.get(session, project_db_id, key)
        if doc is None or doc.row_id is None:
            continue
        if why := doc_privacy.refusal(doc.doc_key, doc.sensitivity, policy):
            closed[doc.doc_key] = why
            continue
        body = docs.render_body(session, doc.row_id, project_id=project_db_id) or doc.preamble or ""
        sources_text.append((doc.doc_key, body))

    notice = ""
    draft = None
    from cod_doc.services import ai_generate
    from cod_doc.services.ai_text import AIBackendError

    try:
        if not sources_text:
            raise AIBackendError(
                "Все выбранные документы закрыты от модели."
                if closed
                else "Не выбраны исходные документы."
            )
        draft, meta = ai_generate.generate_doc_from_sources(
            sources_text, cfg=cfg, intent=intent, target_type=target_type
        )
        notice = f"Draft ready ({meta.input_tokens} in / {meta.output_tokens} out tok)."
        from cod_doc.services import trace_service

        trace_service.record(
            session,
            model=meta.model,
            input_tokens=meta.input_tokens,
            output_tokens=meta.output_tokens,
            duration_ms=meta.duration_ms,
            tool_calls=[{"name": "generate_doc_from_sources"}],
        )
        session.commit()
    except AIBackendError as exc:
        notice = f"AI error: {exc}"

    return templates.TemplateResponse(
        request,
        "_frag/doc_draft.html",
        {
            "project": {"name": proj.entry.name},
            "draft": (
                {
                    "doc_key": draft.doc_key,
                    "title": draft.title,
                    "type": draft.type,
                    "preamble": draft.preamble,
                    "sections": draft.sections,
                    "sources": draft.sources,
                }
                if draft
                else None
            ),
            "intent": intent,
            "notice": notice + closed_note(closed),
            "document_types": _DOCUMENT_TYPES,
        },
    )


@router.post("/p/{slug}/docs/generate/save", response_class=HTMLResponse)
async def doc_generate_save(
    request: Request,
    slug: str,
    db: ProjectDb,
) -> Response:
    proj = get_project(slug)
    session, project_db_id = db
    form = await request.form()
    doc_key = str(form.get("doc_key") or "").strip()
    title = str(form.get("title") or "").strip()
    target_type = str(form.get("type") or "module-spec").strip()
    preamble = str(form.get("preamble") or "")
    section_headings = form.getlist("section_heading")
    section_bodies = form.getlist("section_body")
    sources = form.getlist("source")  # readonly metadata, persisted as frontmatter

    if not doc_key or not title:
        raise ValidationWebError("doc_key и title обязательны")
    try:
        doc_type = DocumentType(target_type)
    except ValueError as exc:
        raise ValidationWebError(f"Неизвестный type: {target_type}") from exc

    from cod_doc.domain.entities import DocumentStatus, Sensitivity

    try:
        doc = docs.create(
            session,
            project_id=project_db_id,
            doc_key=doc_key,
            type=doc_type,
            status=DocumentStatus.DRAFT,
            title=title,
            author="human:web",
            sensitivity=Sensitivity.INTERNAL,
            preamble=preamble,
            frontmatter={"generated_from": [str(s) for s in sources]},
            reason="web:ai-generate",
        )
        assert doc.row_id is not None  # docs.create always assigns a row_id
        section_bodies_str = [str(b) for b in section_bodies]
        for i, (heading, body) in enumerate(
            zip(section_headings, section_bodies_str, strict=False)
        ):
            heading = str(heading).strip()
            if not heading:
                continue
            anchor = heading.lower().replace(" ", "-").replace("/", "-")[:40] or f"section-{i}"
            docs.add_section(
                session,
                project_id=project_db_id,
                document_id=doc.row_id,
                anchor=anchor,
                heading=heading,
                level=2,
                position=i,
                body=body,
                author="human:web",
                reason="ai-generate",
            )

        # Auto-register every source doc as an outgoing link. The AI is asked to
        # use [label](key) markdown, but it often forgets — sources were explicitly
        # chosen as context, so we guarantee the link exists by appending a
        # "Источники" section listing any source that wasn't already linked in
        # the generated bodies. The link parser picks markdown links up on insert.
        all_body_text = "\n".join(section_bodies_str) + "\n" + preamble
        missing_sources = [
            s
            for s in sources
            if s and f"]({s})" not in all_body_text and f"]({s}#" not in all_body_text
        ]
        if missing_sources:
            source_lines = []
            for src_key in missing_sources:
                src_doc = docs.get(session, project_db_id, str(src_key))
                label = src_doc.title if src_doc else str(src_key)
                source_lines.append(f"- [{label}]({src_key})")
            sources_body = (
                "Документ построен на основе следующих контекстных материалов:\n\n"
                + "\n".join(source_lines)
            )
            docs.add_section(
                session,
                project_id=project_db_id,
                document_id=doc.row_id,
                anchor="sources",
                heading="Источники",
                level=2,
                position=len(section_headings),
                body=sources_body,
                author="human:web",
                reason="ai-generate:auto-sources",
            )

        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise ValidationWebError(f"Документ с таким doc_key уже существует: {doc_key}") from exc
    except ValueError as exc:
        session.rollback()
        raise ValidationWebError(str(exc)) from exc
    return RedirectResponse(url=f"/p/{proj.entry.name}/docs/{doc_key}", status_code=303)


def _flash_import_warnings(
    redirect: RedirectResponse, request: Request, warnings: Sequence[CoercedField]
) -> RedirectResponse:
    """ADO-015: carry «what the import had to bend» across the 303 redirect.

    The single-file «Import markdown» button answers with a redirect to the new
    document, so there is no response body an alert could go into — the same
    cookie-flash the task-status forms use carries it instead. Without this the
    Web surface stayed the one place where a coerced `type:` was invisible
    until an export rewrote the file with the fallback; CLI prints the same
    lines, and `/docs/import/apply` returns them as JSON.
    """
    if not warnings:
        return redirect
    message = "Импорт подменил frontmatter: " + "; ".join(w.describe() for w in warnings)
    set_flash_cookie(redirect, request, severity="warning", message=message)
    return redirect


@router.post("/p/{slug}/docs/import", response_class=HTMLResponse)
def docs_import(
    request: Request,
    slug: str,
    db: ProjectDb,
    doc_key: str = Form(""),
    type: str = Form("module-spec"),
    file: UploadFile = File(...),  # noqa: B008 — standard FastAPI form-upload pattern
) -> Response:
    """Upload a markdown file and create a Document + Sections.

    Frontmatter (if present) supplies title / type / status / owner /
    sensitivity; everything else falls back to defensible defaults.
    Sections are split on `## ` headings; preamble is everything before
    the first H2.
    """
    proj = get_project(slug)
    session, project_db_id = db

    if not doc_key.strip():
        raise ValidationWebError("doc_key обязателен")

    try:
        doc_type = DocumentType(type)
    except ValueError as exc:
        raise ValidationWebError(f"Неизвестный type: {type}") from exc

    raw_bytes = file.file.read()
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationWebError("Файл не в UTF-8 — ожидается markdown в кодировке UTF-8.") from exc

    fallback_title = (file.filename or doc_key).rsplit("/", 1)[-1]
    if fallback_title.endswith(".md"):
        fallback_title = fallback_title[:-3]

    try:
        report = imports.import_markdown(
            session,
            project_id=project_db_id,
            doc_key=doc_key.strip(),
            raw_markdown=raw,
            fallback_title=fallback_title,
            fallback_type=doc_type,
            author="human:web",
            reason="web import",
        )
        session.commit()
    except (ValueError, IntegrityError) as exc:
        session.rollback()
        raise ValidationWebError(f"Импорт отклонён: {exc}") from exc

    return _flash_import_warnings(
        RedirectResponse(
            url=f"/p/{proj.entry.name}/docs/{report.document.doc_key}", status_code=303
        ),
        request,
        report.warnings,
    )


@router.get("/p/{slug}/docs/import/scan")
def docs_import_scan(
    request: Request,
    slug: str,
    db: ProjectDb,
    path: str = Query(default="."),
) -> JSONResponse:
    """PCA-400: Scan project folder and return manifest diff vs DB.

    Returns a JSON array of manifest entries:
    ``[{path, doc_key, title, doc_type, sha256_head, status, reason}]``
    where ``status`` ∈ ``new | changed | unchanged | missing``.
    """
    proj = get_project(slug)
    session, project_db_id = db
    try:
        entries = scan_folder(
            session,
            project_id=project_db_id,
            root=proj.entry.root,
            sub_dir=path,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    return JSONResponse(
        [
            {
                "path": e.path,
                "doc_key": e.doc_key,
                "title": e.title,
                "doc_type": e.doc_type,
                "sha256_head": e.sha256_head,
                "status": e.status,
                "reason": e.reason,
            }
            for e in entries
        ]
    )


@router.get("/p/{slug}/docs/import", response_class=HTMLResponse)
def docs_import_page(
    request: Request,
    slug: str,
    path: str = Query(default="."),
) -> HTMLResponse:
    """PCA-401: Bulk import UI — folder manifest with checkboxes."""
    proj = get_project(slug)
    return templates.TemplateResponse(
        request,
        "project/docs_import.html",
        {
            "assist_target": assist_target(screen=SCREEN_DOCS_IMPORT),
            "project": proj.entry,
            "scan_path": path,
            "slug": slug,
        },
    )


@router.post("/p/{slug}/docs/import/apply", response_class=HTMLResponse)
async def docs_import_apply(
    request: Request,
    slug: str,
    db: ProjectDb,
) -> Response:
    """PCA-401: Apply selected files from the bulk-import manifest.

    Expects a JSON body ``{"paths": ["rel/path/file.md", ...]}``.
    Each file is parsed and imported (idempotent: reimport = new revision).
    Returns a JSON summary ``{"imported": N, "errors": [...], "warnings": [...]}``
    where each warning names the file and the frontmatter value that had to be
    coerced to fit an enum (ADO-015).
    """
    proj = get_project(slug)
    session, project_db_id = db

    body = await request.json()
    paths: list[str] = body.get("paths", [])
    if not paths:
        raise HTTPException(400, "paths must be a non-empty list")

    imported = 0
    errors: list[str] = []
    warnings: list[FileWarning] = []

    root = proj.entry.root
    files = imports.ProjectFiles(session, project_db_id, root)
    for rel_path in paths:
        fpath = root / rel_path
        if Path(rel_path).is_absolute() or ".." in Path(rel_path).parts or not fpath.is_file():
            errors.append(f"{rel_path}: file not found")
            continue
        try:
            raw = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            errors.append(f"{rel_path}: {exc}")
            continue

        doc_key = files.key_for(rel_path)
        fallback_title = fpath.stem
        # ADO-026: full-file hash — drift and the export guard compare
        # content_sha256_head against the whole file.
        source_sha = imports._file_sha256(fpath)
        try:
            # WRK-008: savepoint на файл — отказ одного не отменяет уже импортированные.
            with session.begin_nested():
                report = import_or_update_markdown(
                    session,
                    project_id=project_db_id,
                    doc_key=doc_key,
                    raw_markdown=raw,
                    fallback_title=fallback_title,
                    author="human:web",
                    reason="bulk import",
                    source_sha256=source_sha,
                    # ADO-058: real path, otherwise .txt/.rst get "<doc_key>.md"
                    # and show as drift-missing.
                    path=rel_path,
                )
        except Exception as exc:
            errors.append(f"{rel_path}: {exc}")
            continue
        imported += 1
        warnings.extend(
            {
                "path": rel_path,
                "field": w.field,
                "raw": w.raw,
                "applied": w.applied,
                "reason": w.reason,
            }
            for w in report.warnings
        )

    try:
        session.commit()
    except Exception as exc:
        session.rollback()
        raise HTTPException(500, f"Commit failed: {exc}") from exc

    return JSONResponse({"imported": imported, "errors": errors, "warnings": warnings})


@router.post("/p/{slug}/suggestions/run")
def suggestions_run(
    request: Request,
    slug: str,
    db: ProjectDb,
    doc_key: str = Form(...),
) -> JSONResponse:
    """PCA-422 UI: Generate semantic suggestions for one document's sections.

    Form-posted from the doc page «Run suggestions» button.  Best-effort:
    ChromaDB index must already be populated; otherwise returns an empty
    summary with a note.
    """
    from cod_doc.config import Config
    from cod_doc.services import doc_service
    from cod_doc.services.link_service import semantic

    session, project_db_id = db
    doc = doc_service.get(session, project_db_id, doc_key)
    if doc is None or doc.row_id is None:
        raise HTTPException(404, f"Документ не найден: {doc_key}")

    sections = doc_service.get_sections(session, doc.row_id, project_id=project_db_id)
    sec_ids = [s.row_id for s in sections if s.row_id is not None]

    cfg = Config.load()
    total = 0
    for sid in sec_ids:
        try:
            suggs = semantic.suggest_for_section(session, int(sid), cfg, project_id=project_db_id)
            total += len(suggs)
        except Exception:
            pass
    session.commit()
    return JSONResponse({"sections_processed": len(sec_ids), "suggestions_created": total})


@router.post("/p/{slug}/suggestions/{row_id}/accept", response_class=HTMLResponse)
def suggestion_accept(
    request: Request,
    slug: str,
    row_id: int,
    db: ProjectDb,
) -> JSONResponse:
    """PCA-422 UI: Accept a link suggestion.

    Appends ``[title](doc-key)`` to a managed «See also» footer of the
    source section's body via ``patch_section`` (which triggers link
    sync), then sets the suggestion's state to 'accepted'.
    """
    from cod_doc.services import doc_service
    from cod_doc.services.link_service import semantic

    session, project_db_id = db
    sugg = semantic.get_suggestion(session, row_id, project_id=project_db_id)
    if sugg is None or sugg["state"] != "pending":
        raise HTTPException(404, "Suggestion not found or already resolved")

    sec = doc_service.get_section_by_id(session, sugg["from_section_id"], project_id=project_db_id)
    if sec is None:
        raise HTTPException(404, "Section not found")
    # get_doc_by_id уже сверяет проект (AFT-024): чужой документ — None.
    parent_doc = doc_service.get_doc_by_id(session, sec.document_id, project_id=project_db_id)
    if parent_doc is None:
        raise HTTPException(404, "Document not found in project")

    target_doc = doc_service.get(session, project_db_id, sugg["to_doc_key"])
    if target_doc is None:
        raise HTTPException(404, f"Target doc not found: {sugg['to_doc_key']}")

    label = target_doc.title or target_doc.doc_key
    new_link_md = f"[{label}](/{target_doc.doc_key})"
    marker_open = "<!-- cod-doc:see-also -->"
    marker_close = "<!-- /cod-doc:see-also -->"

    body = sec.body or ""
    if marker_open in body and marker_close in body:
        # Append to existing managed block (idempotent — skip if already present)
        if new_link_md not in body:
            body = body.replace(
                marker_close,
                f"- {new_link_md}\n{marker_close}",
            )
    else:
        block = f"\n\n{marker_open}\n**See also:**\n- {new_link_md}\n{marker_close}\n"
        body = body.rstrip() + block

    assert parent_doc.row_id is not None
    doc_service.patch_section(
        session,
        project_id=project_db_id,
        document_id=parent_doc.row_id,
        anchor=sec.anchor,
        new_body=body,
        author="human:web",
        reason=f"accept suggestion #{row_id}",
    )
    semantic.update_suggestion_state(
        session, row_id, "accepted", project_id=project_db_id, author="human:web"
    )
    session.commit()
    return JSONResponse({"accepted": True, "row_id": row_id})


@router.post("/p/{slug}/suggestions/{row_id}/reject", response_class=HTMLResponse)
def suggestion_reject(
    request: Request,
    slug: str,
    row_id: int,
    db: ProjectDb,
) -> JSONResponse:
    """PCA-422 UI: Mark a suggestion as rejected (no body change)."""
    from cod_doc.services.link_service import semantic

    session, project_db_id = db
    if not semantic.update_suggestion_state(
        session, row_id, "rejected", project_id=project_db_id, author="human:web"
    ):
        raise HTTPException(404, "Suggestion not found")
    session.commit()
    return JSONResponse({"rejected": True, "row_id": row_id})


def _doc_node_chain(
    session: Session, project_id: ProjectId, node_id: int | None
) -> list[dict[str, str]]:
    """Крошка раздела документа: node_id → ключ → цепочка предков.

    Документ без раздела (Инбокс) остаётся с прежними крошками.
    """
    if node_id is None:
        return []
    nodes = doc_tree.list_nodes(session, project_id)
    node_key = next((n.node_key for n in nodes if n.row_id == node_id), None)
    if node_key is None:
        return []
    return _crumb_dicts(doc_tree.node_ancestors(nodes, node_key))


@dataclass
class _DocComments:
    """Комментарии документа для страницы: облачка по якорям и общая зона."""

    by_anchor: dict[str, list[CommentView]] = field(default_factory=dict)
    doc_level: list[CommentView] = field(default_factory=list)
    open_count: int = 0
    total: int = 0


def _doc_comments(
    session: Session,
    project_db_id: ProjectId,
    doc_id: int,
    sections_html: list[SectionView],
) -> _DocComments:
    """Комментарии документа; счётчики по секциям дописываются в `sections_html`."""
    from cod_doc.services import comment_service as _comments

    comments_rows = _comments.list_for_document(session, doc_id, project_id=project_db_id)
    comments_by_anchor: dict[str, list[CommentView]] = {}
    doc_level_comments: list[CommentView] = []
    open_count = 0
    for c in comments_rows:
        c_view: CommentView = {
            "row_id": c.row_id,
            "section_id": c.section_id,
            "anchor": c.anchor,
            "quote": c.quote or "",
            "body": c.body,
            "author": c.author,
            "status": c.status,
            "created": c.created,
        }
        if c.status == "open":
            open_count += 1
        if c.anchor:
            comments_by_anchor.setdefault(c.anchor, []).append(c_view)
        else:
            doc_level_comments.append(c_view)
    # Attach per-section comment counts onto the rendered section dicts.
    for section_view in sections_html:
        section_view["comments"] = comments_by_anchor.get(section_view["anchor"], [])
        section_view["open_comments"] = sum(
            1 for c in section_view["comments"] if c["status"] == "open"
        )
    return _DocComments(
        by_anchor=comments_by_anchor,
        doc_level=doc_level_comments,
        open_count=open_count,
        total=len(comments_rows),
    )


def _doc_suggestions(
    session: Session,
    project_db_id: ProjectId,
    doc_id: int,
    sections_db: list[Section],
) -> list[SectionSuggestions]:
    """PCA-422 follow-up: pending semantic-similarity hits, grouped by section."""
    suggestions_by_section: list[SectionSuggestions] = []
    try:
        from cod_doc.services.link_service import semantic as _semantic

        sec_id_to_heading = {s.row_id: s.heading for s in sections_db if s.row_id is not None}
        rows = _semantic.list_suggestions_for_document(
            session,
            project_id=project_db_id,
            document_id=doc_id,
        )
        # Group by from_section
        grouped: dict[int, list[SuggestionHit]] = {}
        for r in rows:
            grouped.setdefault(r["from_section_id"], []).append(
                {
                    "row_id": r["row_id"],
                    "to_doc_key": r["to_doc_key"],
                    "score": round(r["score"], 3),
                }
            )
        for sec_id, items in grouped.items():
            suggestions_by_section.append(
                {
                    "section_id": sec_id,
                    "section_heading": sec_id_to_heading.get(sec_id, "?"),
                    # Renamed from "items" → "suggestions": Jinja's attribute lookup
                    # resolves `grp.items` to the dict.items builtin method, not the
                    # dict key, raising TypeError on `| length`.
                    "suggestions": items,
                }
            )
    except Exception:
        suggestions_by_section = []
    return suggestions_by_section


@router.get("/p/{slug}/docs/{doc_key:path}", response_class=HTMLResponse)
def doc_show(
    request: Request,
    slug: str,
    doc_key: str,
    db: ProjectDb,
    raw: int = 0,
) -> HTMLResponse:
    proj = get_project(slug)
    session, project_db_id = db
    # WUI-002: `?peek=1` — та же карточка фрагментом для шторки, только чтение.
    peek = is_peek(request)
    doc = docs.get(session, project_db_id, doc_key)
    if doc is None or doc.row_id is None:
        if peek:
            return peek_not_found(request, message=f"Документ не найден: {doc_key}")
        raise HTTPException(404, f"Документ не найден: {doc_key}")
    sections_db = docs.get_sections(session, doc.row_id, project_id=project_db_id)
    doc_node_chain = _doc_node_chain(session, project_db_id, doc.node_id)

    # Sidebar nav uses the section anchors regardless of mode — they match
    # the `<section id>` we render below (or the in-page hash, harmless in
    # raw mode since browsers tolerate non-existent fragments).
    sections_nav = [
        {"anchor": s.anchor, "heading": s.heading, "level": s.level} for s in sections_db
    ]

    # Сырой вид — режим полной страницы, шторка всегда отрисованная: ссылки
    # с `?raw=1` намеренно без data-peek (стережёт test_web_peek_links), так
    # что из интерфейса `?peek=1&raw=1` не приходит; пришедший руками `raw`
    # игнорируется, а не ломает фрагмент.
    is_raw = bool(raw) and not peek
    raw_body: str | None = None
    preamble_html: str | None = None
    sections_html: list[SectionView] = []

    if is_raw:
        raw_body = (
            docs.render_body(session, doc.row_id, project_id=project_db_id) or doc.preamble or ""
        )
    else:
        preamble_html = render_markdown(doc.preamble or "") or None
        # WEB-012: expose head revision_id per section so the edit form can
        # send it back as `expected_parent_revision_id` for optimistic
        # concurrency. None when the section has no revisions yet (rare).
        sections_html = [
            {
                "anchor": s.anchor,
                "heading": s.heading,
                "level": s.level,
                "row_id": s.row_id,
                "body": s.body or "",
                "html": render_markdown(s.body or ""),
                "head_rev": revisions.head_for_entity(
                    session, EntityKind.SECTION, s.row_id, project_id=project_db_id
                )
                # Ревизия нужна только форме правки; в шторке правки нет.
                if s.row_id is not None and not peek
                else None,
            }
            for s in sections_db
        ]

    # COD-078: links panel — outgoing links parsed from sections + incoming
    # links from anywhere in the project pointing at this doc_key. All infra
    # touchdowns happen inside link_service so the web layer stays decoupled.
    from cod_doc.services import link_service as links

    outgoing: list[OutgoingLink] = []
    for s in sections_db:
        if s.row_id is None:
            continue
        for link in links.list_for_section(session, s.row_id):
            # COD-079: anchor + label aren't persisted on Link; the schema
            # only carries to_doc_key / to_task_id / to_story_id. The raw
            # parsed string is enough for the panel since the user can
            # follow the doc link.
            outgoing.append(
                {
                    "to_doc_key": link.to_doc_key,
                    "raw": link.raw,
                    "from_section": s.heading,
                    "resolved": link.resolved,
                    "broken_reason": link.broken_reason,
                }
            )

    incoming_groups: dict[str, IncomingGroup] = {}
    for il in links.list_incoming_for_doc(session, project_db_id, doc.doc_key):
        bucket = incoming_groups.setdefault(
            il.source_doc_key,
            {
                "doc_key": il.source_doc_key,
                "title": il.source_doc_title,
                "sections": [],
            },
        )
        bucket["sections"].append({"heading": il.section_heading, "anchor": il.section_anchor})
    incoming = sorted(incoming_groups.values(), key=lambda x: x["doc_key"])

    # Comments on this document — section-anchored bubbles + doc-level zone.
    # Suggested links — pending semantic-similarity hits. Both are page-only:
    # the sheet (WUI-002) is read-only and does not render them.
    comments = (
        _DocComments() if peek else _doc_comments(session, project_db_id, doc.row_id, sections_html)
    )
    suggestions_by_section = (
        [] if peek else _doc_suggestions(session, project_db_id, doc.row_id, sections_db)
    )

    return templates.TemplateResponse(
        request,
        "_frag/peek_doc.html" if peek else "project/doc_show.html",
        {
            "project": {"name": proj.entry.name},
            "rel_panel": relations_panel(
                session, project_db_id, proj.entry.name, f"document:{doc.doc_key}"
            ),
            "linked_questions": question_service.linked_questions(
                session,
                project_db_id,
                target_kind=QuestionLinkKind.DOCUMENT,
                target_ref=doc.doc_key,
            ),
            "doc": {
                "doc_key": doc.doc_key,
                "path": doc.path,
                "doc_id": doc.row_id,
                "title": doc.title,
                "type": str(doc.type),
                "status": str(doc.status),
                "sensitivity": str(doc.sensitivity),
                "owner": doc.owner or "",
                "source_of_truth": doc.source_of_truth,
                "preamble": doc.preamble or "",
                "last_updated": doc.last_updated,
            },
            "doc_node_chain": doc_node_chain,
            # ADO-149: соседи — документы того же раздела дерева (или Инбокса).
            "nav": None
            if peek
            else back_nav(
                request,
                proj.entry.name,
                tab="docs",
                order=doc_tree.doc_keys_in_node(session, project_db_id, doc.node_id),
                current=doc.doc_key,
                href=lambda key: f"/p/{proj.entry.name}/docs/{key}",
                entity_label=entity_labels(session, project_db_id),
            ),
            "sections": sections_nav,
            "is_raw": is_raw,
            "raw_body": raw_body,
            "preamble_html": preamble_html,
            "sections_html": sections_html,
            "outgoing_links": outgoing,
            "incoming_links": incoming,
            "suggestions_by_section": suggestions_by_section,
            "has_sections": bool(sections_db),
            "comments_by_anchor": comments.by_anchor,
            "doc_level_comments": comments.doc_level,
            "open_comment_count": comments.open_count,
            "comment_total": comments.total,
            # шторка (peek_doc.html) base.html не расширяет — переменную не читает
            "assist_target": assist_target("document", doc.doc_key, title=doc.title),
            # ASI-057: блок «Сессии» — только на странице, не в шторке
            "assist_sessions": []
            if peek
            else subject_sessions(request, session, project_db_id, slug, "document", doc.doc_key),
            # ASI-062: «Развернуть документ» — ход ассистента, у документа без секций
            "assist_expand": None
            if peek or sections_db
            else page_action(
                request, session, project_db_id, slug, "document", doc.doc_key, "expand"
            ),
            # ASI-080: «Проверить готовность» — ход check (поглотил сайдбар ADO-114)
            "assist_readiness": None
            if peek
            else page_action(
                request, session, project_db_id, slug, "document", doc.doc_key, "check_readiness"
            ),
            # ASI-063: «Применить комментарии» — ход ассистента, при открытых комментариях
            "assist_apply_comments": None
            if peek or not comments.open_count
            else page_action(
                request, session, project_db_id, slug, "document", doc.doc_key, "apply_comments"
            ),
        },
    )
