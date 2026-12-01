"""Document comments — section-anchored bubbles + doc-level review zone.

Comments are meta on the document: short notes the user pins to a
section (Google-Docs-style) or to the whole doc. «Применить комментарии» —
ход ассистента (ASI-063, ``POST /p/{slug}/assist/turn``), а не маршрут этого
модуля: правки приходят предложениями ``section_patch``, комментарии закрывает
их применение.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from cod_doc.api.deps import get_project, get_project_db
from cod_doc.services import comment_service as comments
from cod_doc.services import doc_service as docs

router = APIRouter()


@router.post(
    "/p/{slug}/docs/{doc_key:path}/comments",
    response_class=HTMLResponse,
)
async def comment_create(
    request: Request,
    slug: str,
    doc_key: str,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
) -> Response:
    proj = get_project(slug)
    session, project_db_id = db
    doc = docs.get(session, project_db_id, doc_key)
    if doc is None or doc.row_id is None:
        raise HTTPException(404, f"Документ не найден: {doc_key}")

    form = await request.form()
    body = str(form.get("body") or "").strip()
    anchor = str(form.get("anchor") or "").strip() or None
    quote = str(form.get("quote") or "").strip() or None

    if not body:
        raise HTTPException(400, "Comment body is required")

    section_id: int | None = None
    if anchor:
        sections = docs.get_sections(session, doc.row_id, project_id=project_db_id)
        sec = next((s for s in sections if s.anchor == anchor), None)
        if sec is None or sec.row_id is None:
            raise HTTPException(404, f"Секция не найдена: {anchor}")
        section_id = sec.row_id

    try:
        comments.create(
            session,
            project_id=project_db_id,
            document_id=doc.row_id,
            section_id=section_id,
            anchor=anchor,
            quote=quote,
            body=body,
            author="human:web",
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    session.commit()

    # Keep the viewport where the user already is: section comments go
    # back to the section anchor; doc-level comments back to the comments
    # zone. Without this the user was always teleported to the bottom of
    # the doc after each comment submit.
    fragment = anchor if anchor else "comments"
    return RedirectResponse(url=f"/p/{proj.entry.name}/docs/{doc_key}#{fragment}", status_code=303)


@router.post(
    "/p/{slug}/docs/{doc_key:path}/comments/{comment_id}/resolve",
    response_class=HTMLResponse,
)
def comment_resolve(
    request: Request,
    slug: str,
    doc_key: str,
    comment_id: int,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
) -> Response:
    proj = get_project(slug)
    session, project_db_id = db
    doc = docs.get(session, project_db_id, doc_key)
    if doc is None or doc.row_id is None:
        raise HTTPException(404, f"Документ не найден: {doc_key}")

    existing = comments.get(session, comment_id, project_id=project_db_id)
    if existing is None or existing.document_id != doc.row_id:
        raise HTTPException(404, "Comment not found in this document")

    fragment = existing.anchor or "comments"
    comments.update_status(
        session, project_id=project_db_id, comment_id=comment_id, new_status="resolved"
    )
    session.commit()
    return RedirectResponse(url=f"/p/{proj.entry.name}/docs/{doc_key}#{fragment}", status_code=303)


@router.post(
    "/p/{slug}/docs/{doc_key:path}/comments/{comment_id}/reopen",
    response_class=HTMLResponse,
)
def comment_reopen(
    request: Request,
    slug: str,
    doc_key: str,
    comment_id: int,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
) -> Response:
    proj = get_project(slug)
    session, project_db_id = db
    doc = docs.get(session, project_db_id, doc_key)
    if doc is None or doc.row_id is None:
        raise HTTPException(404, f"Документ не найден: {doc_key}")

    existing = comments.get(session, comment_id, project_id=project_db_id)
    if existing is None or existing.document_id != doc.row_id:
        raise HTTPException(404, "Comment not found in this document")

    fragment = existing.anchor or "comments"
    comments.update_status(
        session, project_id=project_db_id, comment_id=comment_id, new_status="open"
    )
    session.commit()
    return RedirectResponse(url=f"/p/{proj.entry.name}/docs/{doc_key}#{fragment}", status_code=303)


@router.post(
    "/p/{slug}/docs/{doc_key:path}/comments/{comment_id}/delete",
    response_class=HTMLResponse,
)
def comment_delete(
    request: Request,
    slug: str,
    doc_key: str,
    comment_id: int,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
) -> Response:
    proj = get_project(slug)
    session, project_db_id = db
    doc = docs.get(session, project_db_id, doc_key)
    if doc is None or doc.row_id is None:
        raise HTTPException(404, f"Документ не найден: {doc_key}")

    existing = comments.get(session, comment_id, project_id=project_db_id)
    if existing is None or existing.document_id != doc.row_id:
        raise HTTPException(404, "Comment not found in this document")

    fragment = existing.anchor or "comments"
    comments.delete(session, comment_id, project_id=project_db_id)
    session.commit()
    return RedirectResponse(url=f"/p/{proj.entry.name}/docs/{doc_key}#{fragment}", status_code=303)


@router.get(
    "/p/{slug}/docs/{doc_key:path}/comments.json",
    response_class=JSONResponse,
)
def comments_json(
    request: Request,
    slug: str,
    doc_key: str,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
) -> JSONResponse:
    """Read-only JSON dump — handy for the bubble click-popovers."""
    session, project_db_id = db
    doc = docs.get(session, project_db_id, doc_key)
    if doc is None or doc.row_id is None:
        raise HTTPException(404, f"Документ не найден: {doc_key}")

    rows = comments.list_for_document(session, doc.row_id, project_id=project_db_id)
    return JSONResponse(
        [
            {
                "row_id": c.row_id,
                "section_id": c.section_id,
                "anchor": c.anchor,
                "quote": c.quote,
                "body": c.body,
                "author": c.author,
                "status": c.status,
                "created": c.created.isoformat(),
            }
            for c in rows
        ]
    )
