"""Журнал ревизий проекта и страница одной ревизии с полным диффом (ASI-075)."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from datetime import datetime

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from cod_doc.api.deps import ProjectDb, get_project, try_open_project_db
from cod_doc.api.web.assist_ui import SCREEN_REVISIONS, assist_target
from cod_doc.api.web.snippets import diff_lines
from cod_doc.api.web.templates_env import templates
from cod_doc.domain.entities import EntityKind, Revision
from cod_doc.domain.ids import ProjectId
from cod_doc.services import activity_service, entity_ref_service
from cod_doc.services import revision_service as revisions
from cod_doc.services.curator_ops import CuratorOpError
from cod_doc.services.curator_ops.graph_ops import annotation_scope
from cod_doc.services.entity_ref_service import EntityRef

router = APIRouter()

REVISIONS_PAGE_LIMIT = 50
#: Потолок диффа на странице ревизии без ``?full=1``: строки и символы (одна строка
#: тела секции размера не ограничена).
REVISION_DIFF_MAX_LINES = 2000
REVISION_DIFF_MAX_CHARS = 200_000
#: Сколько событий ``revision.annotated`` сущности читать, чтобы найти пояснения ревизии.
ANNOTATIONS_SCAN_LIMIT = 200


def _as_kind(value: object) -> EntityKind | None:
    """Вид сущности ревизии; незнакомое (легаси) значение — None, а не 500."""
    try:
        return EntityKind(str(value))
    except ValueError:
        return None


def _entity_href(slug: str, ref: EntityRef) -> str:
    """Страница сущности по её публичному ключу (ADO-124)."""
    base = f"/p/{slug}"
    if ref.kind is EntityKind.TASK:
        return f"{base}/tasks/{ref.ref}"
    if ref.kind is EntityKind.DOCUMENT:
        return f"{base}/docs/{ref.ref}"
    if ref.kind is EntityKind.SECTION:
        return f"{base}/docs/{ref.ref}#{ref.anchor}"
    if ref.kind is EntityKind.STORY:
        return f"{base}/stories/{ref.ref}"
    if ref.kind is EntityKind.ADR:
        return f"{base}/adr/{ref.ref}"
    # План адресуется row_id — так устроен маршрут /plans/{plan_id}.
    return f"{base}/plans/{ref.row_id}"


class _EntityCell(TypedDict):
    kind: str
    label: str
    href: str | None
    missing: bool
    title: str


class _RevisionRow(TypedDict):
    revision_id: str
    entity_kind: str
    entity_id: int
    entity: _EntityCell
    author: str
    at: datetime | None
    reason: str
    diff_preview: str


class _DiffView(TypedDict):
    is_json: bool
    json: str
    lines: list[dict[str, str]]
    truncated: bool
    total_lines: int


def _entity_cell(
    slug: str,
    kind: str,
    row_id: int,
    refs: dict[tuple[EntityKind, int], EntityRef],
) -> _EntityCell:
    """Ячейка «сущность» журнала: публичный ключ и ссылка вместо `kind#row_id`.

    `entity_id` ревизии — внутренний row_id; ссылка на `/tasks/154` была бы
    404. Удалённая сущность остаётся текстом без ссылки, с пометкой; у видов
    без своей страницы (task_doc, link, …) — просто `kind#row_id`.
    """
    plain = f"{kind}#{row_id}"
    entity_kind = _as_kind(kind)
    if entity_kind is None:
        return {"kind": kind, "label": plain, "href": None, "missing": False, "title": ""}
    ref = refs.get((entity_kind, row_id))
    if ref is None:
        return {
            "kind": kind,
            "label": plain,
            "href": None,
            "missing": entity_kind in entity_ref_service.RESOLVERS,
            "title": "",
        }
    label = f"{ref.ref}#{ref.anchor}" if ref.anchor else ref.ref
    return {
        "kind": kind,
        "label": f"{kind} {label}",
        "href": _entity_href(slug, ref),
        "missing": False,
        "title": f"{ref.title} ({plain})",
    }


@router.get("/p/{slug}/revisions", response_class=HTMLResponse)
def revisions_log(
    request: Request,
    slug: str,
    entity_kind: str | None = None,
    entity_id: int | None = None,
) -> HTMLResponse:
    """Project-wide revisions log, optionally narrowed to one entity."""
    proj = get_project(slug)

    kind_filter: EntityKind | None = None
    kind_invalid = False
    if entity_kind:
        try:
            kind_filter = EntityKind(entity_kind)
        except ValueError:
            kind_invalid = True

    rows: list[_RevisionRow] = []
    db_available = False
    with try_open_project_db(slug) as (session, project_db_id):
        if session is not None and project_db_id is not None:
            db_available = True
            found = revisions.list_for_project(
                session,
                project_db_id,
                limit=REVISIONS_PAGE_LIMIT,
                entity_kind=kind_filter,
                entity_id=entity_id if not kind_invalid else None,
            )
            # ADO-124: публичные ключи сущностей — пачкой на вид, не на строку.
            refs = entity_ref_service.resolve(
                session,
                project_db_id,
                (
                    (kind, r.entity_id)
                    for r in found
                    if (kind := _as_kind(r.entity_kind)) is not None
                ),
            )
            for r in found:
                rows.append(
                    {
                        "revision_id": r.revision_id,
                        "entity_kind": r.entity_kind.value
                        if isinstance(r.entity_kind, EntityKind)
                        else str(r.entity_kind),
                        "entity_id": r.entity_id,
                        "entity": _entity_cell(
                            proj.entry.name, str(r.entity_kind), r.entity_id, refs
                        ),
                        "author": r.author,
                        "at": r.at,
                        "reason": r.reason or "",
                        "diff_preview": revisions.diff_preview(r.diff),
                    }
                )

    return templates.TemplateResponse(
        request,
        "project/revisions.html",
        {
            "assist_target": assist_target(screen=SCREEN_REVISIONS),
            "project": {"name": proj.entry.name},
            "revisions": rows,
            "db_available": db_available,
            "entity_kind": kind_filter.value if kind_filter else "",
            "entity_id": entity_id,
            "kind_invalid": kind_invalid,
            "kind_options": [k.value for k in EntityKind],
            "limit": REVISIONS_PAGE_LIMIT,
        },
    )


def _unglue(lines: list[str]) -> list[str]:
    """Разлепить заголовки, склеенные хранением (``lineterm=""``, см. ``revert_service``).

    ``--- a+++ b@@ -1 +1 @@<первая строка>`` → три строки заголовка и строка тела; у
    следующих ханков ``@@ … @@`` склеен со своей первой строкой. Только ``str.find``:
    тело секции размера не ограничено, регулярка с откатом здесь не нужна.
    """
    out: list[str] = []
    for i, line in enumerate(lines):
        rest = line
        if i == 0 and rest.startswith("--- ") and (plus := rest.find("+++ ", 4)) > 0:
            out.append(rest[:plus])
            rest = rest[plus:]
            if (hunk := rest.find("@@ -")) > 0:
                out.append(rest[:hunk])
                rest = rest[hunk:]
        if rest.startswith("@@ -") and (end := rest.find(" @@", 4)) > 0 and rest[end + 3 :]:
            out.append(rest[: end + 3])
            rest = rest[end + 3 :]
        out.append(rest)
    return out


def _diff_view(diff: str, *, full: bool) -> _DiffView:
    """Дифф для страницы: unified — строки с видом, JSON полей — отформатированный текст.

    Без ``full`` режется по ``REVISION_DIFF_MAX_CHARS`` и ``REVISION_DIFF_MAX_LINES``.
    """
    text = revisions.diff_text(diff)
    is_json = False
    if len(text) <= revisions.DIFF_PREVIEW_PARSE_MAX and text.lstrip()[:1] in ("{", "["):
        try:
            text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
            is_json = True
        except json.JSONDecodeError:
            pass
    truncated = not full and len(text) > REVISION_DIFF_MAX_CHARS
    lines = (text[:REVISION_DIFF_MAX_CHARS] if truncated else text).splitlines()
    if not is_json:
        lines = _unglue(lines)
    total = len(lines)
    if not full and total > REVISION_DIFF_MAX_LINES:
        lines, truncated = lines[:REVISION_DIFF_MAX_LINES], True
    shown = "\n".join(lines)
    return {
        "is_json": is_json,
        "json": shown if is_json else "",
        "lines": [] if is_json else diff_lines(shown),
        "truncated": truncated,
        "total_lines": total,
    }


def _annotations(session: Session, project_id: ProjectId, rev: Revision) -> list[dict[str, object]]:
    """События ``revision.annotated`` этой ревизии: пишутся в области её сущности."""
    try:
        scope_kind, scope_id = annotation_scope(session, project_id, rev.entity_kind, rev.entity_id)
    except CuratorOpError:  # сущность удалена — области нет, пояснений не найти
        return []
    page = activity_service.list_events(
        session, project_id, kind="revision.annotated", scope_kind=scope_kind,
        scope_id=scope_id, limit=ANNOTATIONS_SCAN_LIMIT,
    )  # fmt: skip
    notes: list[dict[str, object]] = []
    for e in page["items"]:
        if e["payload"].get("revision_id") != rev.revision_id:
            continue
        questions = e["payload"].get("questions")
        notes.append(
            {
                "author": e["actor_id"] or e["actor_kind"],
                "ts": e["ts"],
                "summary": str(e["payload"].get("summary") or ""),
                "questions": [str(q) for q in questions] if isinstance(questions, list) else [],
            }
        )
    return notes


@router.get("/p/{slug}/revisions/{revision_id}", response_class=HTMLResponse)
def revision_show(
    request: Request,
    slug: str,
    revision_id: str,
    db: ProjectDb,
    full: bool = False,
) -> HTMLResponse:
    """Одна ревизия: полный дифф, пояснения, соседние ревизии сущности."""
    proj = get_project(slug)
    session, project_id = db
    rev = revisions.get(session, revision_id, project_id=project_id)
    if rev is None:  # в том числе ревизия чужого проекта общей БД
        raise HTTPException(404, f"Ревизия не найдена: {revision_id}")
    kind = rev.entity_kind
    refs = entity_ref_service.resolve(session, project_id, [(kind, rev.entity_id)])
    entity = _entity_cell(proj.entry.name, kind.value, rev.entity_id, refs)
    history = [
        r.revision_id
        for r in revisions.list_for_entity(session, kind, rev.entity_id, project_id=project_id)
    ]
    pos = history.index(rev.revision_id)
    return templates.TemplateResponse(
        request,
        "project/revision_show.html",
        {
            "project": {"name": proj.entry.name},
            "rev": rev,
            "entity": entity,
            "diff": _diff_view(rev.diff, full=full),
            "max_lines": REVISION_DIFF_MAX_LINES,
            "prev_id": history[pos - 1] if pos > 0 else None,
            "next_id": history[pos + 1] if pos + 1 < len(history) else None,
            "annotations": _annotations(session, project_id, rev),
            "assist_target": assist_target(
                "revision", rev.revision_id, title=f"{entity['label']} · {rev.revision_id}"
            ),
        },
    )
