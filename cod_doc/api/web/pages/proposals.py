"""ACU-011 (RFC 28 §3.6): предложения куратора и ассистента — разбор в вебе.

Routes:
- ``GET  /p/{slug}/proposals?source=all|curator|assist`` — ждущие ``doc_patch``: операция,
  обоснование, diff; фильтр по источнику (ASI-058); ниже — открытые вопросы ``agent:curator``.
- ``POST /p/{slug}/proposals/{approval_id}/approve`` — одобрить: правка применяется
  в той же транзакции (ACU-009) либо approval истекает как устаревший.
- ``POST /p/{slug}/proposals/{approval_id}/deny``    — отклонить с причиной.

Пишет только ``approval_service.resolve`` (``resolve_proposal``, общая с лентой ассистента)
от владельца OIDC-сессии под ``identity_scope`` (``web_author``; без сессии — ``human:web``);
ORM здесь не трогается (RFC 26 §5.1). Ошибки и исход «устарело» возвращаются на страницу
через ``?error=`` / ``?notice=``, а не голым 400.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Any, Final
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from cod_doc.api.deps import get_project, get_project_db
from cod_doc.api.web._author import web_author
from cod_doc.api.web.assist_identity import identity_scope
from cod_doc.api.web.snippets import diff_lines
from cod_doc.api.web.templates_env import templates
from cod_doc.domain.entities import ASSIST_AUTHOR, QuestionStatus
from cod_doc.services import (
    approval_service,
    curator_ops,
    curator_service,
    question_service,
    request_identity,
)

router = APIRouter()

_PENDING_LIMIT = 200
#: Чип фильтра → (подпись, ``requested_by``); прочие значения ``source`` — «Все».
_SOURCES: Final[dict[str, tuple[str, str | None]]] = {
    "all": ("Все", None),
    "curator": ("Куратор", curator_service.CURATOR_AUTHOR),
    "assist": ("Ассистент", ASSIST_AUTHOR),
}


def _proposal_row(item: dict[str, Any]) -> dict[str, Any]:
    payload = item.get("payload") or {}
    extra = payload.get("extra") or {}
    args = payload.get("args") or {}
    op = str(payload.get("op", "?"))
    cop = curator_ops.CURATOR_OPS.get(op)
    subject = " · ".join(str(args[k]) for k in (cop.subject_keys if cop else ()) if k in args)
    sid = str(extra.get("session_id") or "") if item.get("requested_by") == ASSIST_AUTHOR else ""
    return {
        "approval_id": item["approval_id"],
        "requested_at": item.get("requested_at"),
        "op": op,
        "title": subject or str(args.get("title") or op),
        "args": args,
        "rationale": payload.get("rationale") or "",
        "diff_lines": diff_lines(str(payload.get("diff") or "")),
        "session_id": sid,
        "basis": extra.get("basis") or (),
    }


def _back(slug: str, *, error: str | None = None, notice: str | None = None) -> RedirectResponse:
    url = f"/p/{slug}/proposals"
    if error:
        url += f"?error={quote(error)}"
    elif notice:
        url += f"?notice={quote(notice)}"
    return RedirectResponse(url, status_code=303)


@router.get("/p/{slug}/proposals", response_class=HTMLResponse)
def proposals_list(
    request: Request,
    slug: str,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
    error: str | None = None,
    notice: str | None = None,
    source: str = "all",
) -> HTMLResponse:
    """Ждущие предложения doc_patch (фильтр по источнику) и открытые вопросы куратора."""
    proj = get_project(slug)
    session, project_id = db
    source = source if source in _SOURCES else "all"

    def pending(requested_by: str | None, limit: int) -> dict[str, Any]:
        return approval_service.list_approvals(
            session, project_id, status=approval_service.PENDING,
            approval_type=approval_service.DOC_PATCH, requested_by=requested_by, limit=limit,
        )  # fmt: skip

    page = pending(_SOURCES[source][1], _PENDING_LIMIT)
    chips = [
        (label, pending(by, 1)["total"], f"/p/{slug}/proposals?source={key}", key == source)
        for key, (label, by) in _SOURCES.items()
    ]
    questions = [
        {"question_id": q.question_id, "title": q.title, "priority": q.priority.value}
        for q in question_service.list_for_project(session, project_id, status=QuestionStatus.OPEN)
        if q.author == curator_service.CURATOR_AUTHOR
    ]
    return templates.TemplateResponse(
        request,
        "project/proposals.html",
        {
            "project": {"name": proj.entry.name},
            # Не `items`: у словаря в Jinja это метод, и цикл молча пошёл бы по нему.
            "proposals": [_proposal_row(item) for item in page["items"]],
            "total": page["total"],
            "chips": chips,
            "curator_questions": questions,
            "error": error,
            "notice": notice,
        },
    )


@dataclass(frozen=True, slots=True)
class ProposalOutcome:
    """Итог решения: ``status`` approval после него; ``error`` — отказ операции (ничего не записано)."""

    status: str | None
    error: str | None = None


def resolve_proposal(
    session: Session,
    project_id: int,
    approval_id: str,
    *,
    decision: str,
    resolved_by: str,
    comment: str | None = None,
    edited_args: dict[str, Any] | None = None,
) -> ProposalOutcome:
    """``approval_service.resolve`` и коммит; общая для «Предложений» и ленты ассистента (ASI-055).

    Нет approval — 404; отказ операции или уже решённый approval — ``error`` после отката.
    Отказ в доступе (``AccessDeniedError``) не глотается: его переводит в 403 вызывающий.
    """
    try:
        result = approval_service.resolve(
            session, project_id, approval_id, decision=decision, resolved_by=resolved_by,
            comment=comment, edited_args=edited_args,
        )  # fmt: skip
        session.commit()
    except LookupError as exc:
        session.rollback()
        raise HTTPException(404, f"Предложение не найдено: {approval_id}") from exc
    except (ValueError, curator_ops.CuratorOpError) as exc:
        session.rollback()
        return ProposalOutcome(None, str(exc))
    except Exception:  # отказ в доступе и прочее — откат и наверх
        session.rollback()
        raise
    return ProposalOutcome(str(result["approval"]["status"]))


def _resolve(
    request: Request,
    session: Session,
    project_id: int,
    slug: str,
    approval_id: str,
    *,
    decision: str,
    comment: str | None,
) -> RedirectResponse:
    try:
        with identity_scope(request, slug):
            outcome = resolve_proposal(
                session, project_id, approval_id, decision=decision,
                resolved_by=web_author(request), comment=comment,
            )  # fmt: skip
    except request_identity.AccessDeniedError as exc:
        raise HTTPException(403, str(exc)) from exc
    if outcome.error is not None:
        return _back(slug, error=outcome.error)
    if outcome.status == "expired":
        return _back(
            slug,
            notice="Правка устарела — документ изменили после предложения; ничего не записано.",
        )
    done = "Применено" if decision == "approve" else "Отклонено"
    return _back(slug, notice=f"{done}: {approval_id[:8]}")


@router.post("/p/{slug}/proposals/{approval_id}/approve")
def proposal_approve(
    request: Request,
    slug: str,
    approval_id: str,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
) -> RedirectResponse:
    session, project_id = db
    return _resolve(
        request, session, project_id, slug, approval_id, decision="approve", comment=None
    )


@router.post("/p/{slug}/proposals/{approval_id}/deny")
def proposal_deny(
    request: Request,
    slug: str,
    approval_id: str,
    db: Annotated[tuple[Session, int], Depends(get_project_db)],
    reason: Annotated[str, Form()] = "",
) -> RedirectResponse:
    session, project_id = db
    return _resolve(
        request,
        session,
        project_id,
        slug,
        approval_id,
        decision="deny",
        comment=reason.strip() or None,
    )
