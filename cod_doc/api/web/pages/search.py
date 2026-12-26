"""OBI-040: /p/<slug>/search — unified FTS5 search across tasks/docs/stories/ADRs."""

from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from cod_doc.api.deps import ProjectDb, get_config, get_project
from cod_doc.api.web.assist_ui import SCREEN_SEARCH, assist_target, assist_ui
from cod_doc.api.web.navigation import hit_url
from cod_doc.api.web.snippets import fts_snippet
from cod_doc.api.web.templates_env import templates
from cod_doc.domain.entities import SearchScope
from cod_doc.services import search_service
from cod_doc.services.assist_service import policy

router = APIRouter()

_SCOPES = [s.value for s in SearchScope]


@router.get("/p/{slug}/search", response_class=HTMLResponse)
def search_page(
    request: Request,
    slug: str,
    db: ProjectDb,
    q: str = "",
    scope: str | None = None,
    limit: int = 20,
    index_error: str | None = None,
) -> HTMLResponse:
    """Search form + result groups.

    CUR-010: a project DB that predates migration 0023 has no
    ``db_search_idx`` table — ``search_service.search`` raises
    ``SearchIndexMissing`` instead of the raw ``OperationalError`` that used
    to bubble up as an unhandled 500. Caught here and rendered as a plain
    message on the page (``index_error`` also arrives via the query string
    when ``search_reindex`` below hits the same guard and redirects back).
    """
    proj = get_project(slug)
    session, project_id = db

    result: search_service.SearchResult | None = None
    error_message = index_error
    unknown_scope = bool(scope) and scope not in _SCOPES
    if unknown_scope:
        error_message = f"Неизвестный scope «{scope}». Допустимые: {', '.join(_SCOPES)}."
    elif q.strip():
        try:
            result = search_service.search(
                session,
                project_id=project_id,
                query=q,
                scope=(scope or None),
                limit=limit,
            )
        except search_service.SearchIndexMissing as exc:
            error_message = str(exc)
        else:
            # Decorate each hit with a deep link; the snippet is raw indexed
            # text (markdown with HTML) — escaped here, only <mark> survives.
            # Выключенный ассистент (ASI-060): хит его сессии остаётся, но без ссылки в 404.
            assist_on = assist_ui(slug).enabled
            for kind, hits in result["by_kind"].items():
                for h in hits:
                    h["url"] = (
                        hit_url(slug, kind, h["ref"]) if kind != "assist" or assist_on else None
                    )
                    h["snippet"] = fts_snippet(h["snippet"])

    return templates.TemplateResponse(
        request,
        "project/search.html",
        {
            "assist_target": assist_target(screen=SCREEN_SEARCH),
            "project": proj.entry,
            "q": q,
            "scope": scope,
            "result": result,
            "index_error": error_message,
            "scopes": _SCOPES,
        },
        status_code=422 if unknown_scope else 200,
    )


@router.post("/p/{slug}/search/reindex")
def search_reindex(
    slug: str,
    db: ProjectDb,
) -> RedirectResponse:
    """Rebuild FTS index for this project."""
    session, project_id = db
    try:
        level = policy.policy_get(session, project_id, cfg=get_config()).effective_level
        counts = search_service.reindex_all(session, project_id, assist_level=level)
    except search_service.SearchIndexMissing as exc:
        session.rollback()
        return RedirectResponse(
            url=f"/p/{slug}/search?q=&index_error={quote(str(exc))}",
            status_code=303,
        )
    session.commit()
    # Pass counts as a flash via query string — kept simple for now.
    total = counts.get("total", 0)
    return RedirectResponse(
        url=f"/p/{slug}/search?q=&reindexed={total}",
        status_code=303,
    )
