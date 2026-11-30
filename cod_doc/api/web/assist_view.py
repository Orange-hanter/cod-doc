"""Реплики и сессии ассистента для страниц предметов (RFC 37 §10, §16.6; ASI-049, ASI-057).

Общее для панели (``pages/assist.py``) и страниц вопроса и документа: модуль маршрутов
страницы предметов не импортируют. Выборка — под ``identity_scope`` теми же сервисными
чтениями, что у панели: не пущенный к ассистенту не видит и его сессий.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlencode

from cod_doc.api.deps import get_config
from cod_doc.api.web import relations
from cod_doc.api.web.assist_identity import identity_scope
from cod_doc.api.web.assist_ui import assist_ui
from cod_doc.api.web.markdown import render_markdown
from cod_doc.domain.entities import AssistMessageKind
from cod_doc.services import approval_service, assist_service
from cod_doc.services.assist_service import AssistError, TargetRef, policy
from cod_doc.services.request_identity import AccessDeniedError

if TYPE_CHECKING:
    from collections.abc import Iterable

    from sqlalchemy.orm import Session
    from starlette.requests import Request

    from cod_doc.domain.entities import AssistMessage

_STUB_KINDS: Final = frozenset({"proposal", "remark"})
#: Реплики треда предмета: без шагов чтения, evidence и ошибок (§16.6).
THREAD_KINDS: Final = frozenset(
    {
        AssistMessageKind.TEXT,
        AssistMessageKind.REPLY,
        AssistMessageKind.CLARIFY,
        AssistMessageKind.PROPOSAL,
        AssistMessageKind.SUMMARY,
    }
)
THREAD_SESSIONS: Final = 20
THREAD_LIMIT: Final = 30
SESSIONS_LIMIT: Final = 5
#: Разделы ADR в теле черновика (поля ``adr_create``, ASI-036).
_ADR_FIELDS: Final = (
    ("context", "Контекст"),
    ("decision", "Решение"),
    ("alternatives", "Альтернативы"),
    ("consequences", "Последствия"),
)


def ref_href(slug: str, ref: str) -> str:
    """Ссылка на объект по ref RFC 39 (``question:Q-001``); ``""`` — у объекта нет страницы."""
    # url: ref приходит из корпуса и может нести javascript: — ссылка только внутренняя.
    return "" if ref.startswith("url:") else relations.href(slug, ref)


def evidence_index(slug: str, messages: Iterable[AssistMessage]) -> dict[str, dict[str, Any]]:
    """Цитаты сессии по id (``E1``) со ссылкой на источник."""
    return {
        e["id"]: {**e, "href": ref_href(slug, e.get("ref", ""))}
        for m in messages
        if m.kind is AssistMessageKind.EVIDENCE and isinstance(m.payload, list)
        for e in m.payload
        if isinstance(e, dict) and "id" in e
    }


def message_view(
    msg: AssistMessage,
    slug: str,
    evidence: dict[str, dict[str, Any]],
    cards: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Реплика → аргументы ``ui.thread_message``; цитаты — через индекс evidence сессии."""
    kind = msg.kind.value
    payload = msg.payload if isinstance(msg.payload, dict) else {}
    view: dict[str, Any] = {
        "seq": msg.seq, "role": msg.role.value, "kind": kind, "author": msg.author,
        "when": msg.created_at, "assumptions": payload.get("assumptions") or (), "blocks": [],
        "options": list(enumerate(payload.get("options") or ())) if kind == "clarify" else None,
    }  # fmt: skip
    if kind == "step":
        view["line"] = f"прочитано: {msg.body}"
    elif kind == "proposal" and str(payload.get("approval_id")) in cards:
        view["proposal"] = cards[str(payload["approval_id"])]
    elif kind in _STUB_KINDS:
        view["line"] = f"{kind} {payload.get('approval_id') or msg.seq}"
    elif isinstance(payload.get("blocks"), list):
        view["blocks"] = [
            {
                "html": render_markdown(b.get("text", "")),
                "confirmed": bool(b.get("confirmed")),
                "cites": [evidence[c] for c in b.get("cites", []) if c in evidence],
            }
            for b in payload["blocks"]
        ]
    else:
        view["blocks"] = [{"html": render_markdown(msg.body), "confirmed": None, "cites": []}]
    return view


def _adr_draft(slug: str, a: approval_service.Approval) -> dict[str, Any]:
    """Ожидающее ``adr_create`` → карточка «Черновик ассистента»: тело ADR markdown'ом."""
    args = a.payload.get("args") or {}
    extra = a.payload.get("extra") or {}
    body = "\n\n".join(
        f"### {label}\n\n{args[k]}" for k, label in _ADR_FIELDS if isinstance(args.get(k), str)
    )
    sid = str(extra.get("session_id", ""))
    return {
        "id": a.approval_id,
        "sid": sid,
        "base": f"/p/{slug}/assist/{sid}/proposals/{a.approval_id}",
        "title": str(args.get("title") or a.approval_id),
        "body_html": render_markdown(body),
        "dropped": extra.get("dropped_blocks") or (),
    }


def question_assist(
    request: Request, session: Session, pid: int, slug: str, qid: str
) -> dict[str, Any]:
    """Тред всех сессий вопроса и черновики ADR; ``{}`` — ассистент выключен или не виден."""
    if not assist_ui(slug).enabled:
        return {}
    cfg = get_config()
    try:
        with identity_scope(request, slug):
            caller = policy.caller_for_read()
            rows = assist_service.list_sessions(
                session, pid, caller=caller, cfg=cfg, target=TargetRef("question", qid),
                limit=THREAD_SESSIONS,
            )  # fmt: skip
            views = [
                assist_service.get(session, pid, r.session_id, caller=caller, cfg=cfg) for r in rows
            ]
    except AssistError, AccessDeniedError:
        return {}
    thread = sorted(
        ((m, v.session.session_id) for v in views for m in v.messages if m.kind in THREAD_KINDS),
        key=lambda ms: (ms[0].created_at, ms[1], ms[0].seq),
    )
    evidence = {v.session.session_id: evidence_index(slug, v.messages) for v in views}
    pending = (
        approval_service.get(session, pid, str(m.payload.get("approval_id")))
        for m, _sid in thread
        if m.kind is AssistMessageKind.PROPOSAL and isinstance(m.payload, dict)
    )
    return {
        "thread": [message_view(m, slug, evidence[sid], {}) for m, sid in thread[-THREAD_LIMIT:]],
        "thread_total": len(thread),
        "thread_href": f"/p/{slug}/assist?{urlencode({'kind': 'question', 'ref': qid})}",
        "drafts": [
            _adr_draft(slug, a)
            for a in pending
            if a is not None
            and a.status == approval_service.PENDING
            and a.payload.get("op") == "adr_create"
        ],
    }


def subject_sessions(
    request: Request, session: Session, pid: int, slug: str, kind: str, ref: str
) -> list[Any]:
    """Последние ``SESSIONS_LIMIT`` сессий предмета для блока «Сессии»; пусто — не виден."""
    if not assist_ui(slug).enabled:
        return []
    try:
        with identity_scope(request, slug):
            return list(
                assist_service.list_sessions(
                    session,
                    pid,
                    caller=policy.caller_for_read(),
                    cfg=get_config(),
                    target=TargetRef(kind, ref),
                    limit=SESSIONS_LIMIT,
                )
            )
    except AssistError, AccessDeniedError:
        return []
