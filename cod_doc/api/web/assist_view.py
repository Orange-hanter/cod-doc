"""Реплики и сессии ассистента для страниц предметов (RFC 37 §10, §16.6; ASI-049, ASI-057).

Общее для панели (``pages/assist.py``) и страниц вопроса и документа: модуль маршрутов
страницы предметов не импортируют. Выборка — под ``identity_scope`` теми же сервисными
чтениями, что у панели: не пущенный к ассистенту не видит и его сессий.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Final, NotRequired, TypedDict
from urllib.parse import urlencode

from cod_doc.api.deps import get_config
from cod_doc.api.web import relations
from cod_doc.api.web._author import AUTHOR
from cod_doc.api.web.assist_identity import identity_scope
from cod_doc.api.web.assist_ui import assist_ui
from cod_doc.api.web.markdown import render_markdown
from cod_doc.domain.entities import AssistAccessLevel, AssistMessageKind
from cod_doc.domain.ids import ProjectId
from cod_doc.services import approval_service, assist_service, llm_gateway
from cod_doc.services.assist_service import AssistAccessError, AssistError, TargetRef, policy
from cod_doc.services.assist_service.lenses import resolve_target
from cod_doc.services.assist_service.turns import budget_left, question_owner
from cod_doc.services.request_identity import AccessDeniedError

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from sqlalchemy.orm import Session
    from starlette.requests import Request

    from cod_doc.config import Config
    from cod_doc.domain.entities import AssistMessage, AssistSession
    from cod_doc.domain.json_types import JsonObject, JsonValue
    from cod_doc.services.assist_service.lenses import QuickAction

_STUB_KINDS: Final = frozenset({"proposal"})
#: Тяжесть замечания → тон баннера Ledger.
_REMARK_TONE: Final = {"error": "signal", "warn": "warn", "info": "info"}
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
LLM_OFF: Final = "LLM не настроен на узле"
_SCOPE_LABEL: Final = {"project": "проекта", "member": "участника"}
#: Разделы ADR в теле черновика (поля ``adr_create``, ASI-036).
_ADR_FIELDS: Final = (
    ("context", "Контекст"),
    ("decision", "Решение"),
    ("alternatives", "Альтернативы"),
    ("consequences", "Последствия"),
)


class BlockView(TypedDict):
    html: str
    confirmed: bool | None
    cites: list[JsonObject]


class RemarkView(TypedDict):
    tone: str
    text: str
    ref: str
    ref_kind: str
    href: str
    rule: JsonValue
    cites: list[JsonObject]
    can_generate: bool


class ProposalCard(TypedDict):
    """Approval ``doc_patch`` → контекст ``_frag/assist_proposal.html``."""

    id: str
    sid: str
    base: str
    op: str
    title: str
    diff_lines: list[dict[str, str]]
    state: str
    rationale: str
    basis: JsonValue
    dropped: JsonValue
    resolved_by: str | None
    comment: str | None
    editable: bool
    closes: int


class MessageView(TypedDict):
    """Аргументы ``ui.thread_message``."""

    seq: int
    role: str
    kind: str
    author: str
    when: datetime
    assumptions: JsonValue | tuple[()]
    blocks: list[BlockView]
    options: list[tuple[int, JsonValue]] | None
    quote: JsonValue
    line: NotRequired[str]
    remark: NotRequired[RemarkView]
    proposal: NotRequired[ProposalCard]


class AdrDraft(TypedDict):
    id: str
    sid: str
    base: str
    title: str
    body_html: str
    dropped: object


class QuestionAssistView(TypedDict, total=False):
    """Пустой — ассистент выключен или не виден."""

    thread: list[MessageView]
    thread_total: int
    thread_href: str
    drafts: list[AdrDraft]


class PageAction(TypedDict):
    action: QuickAction
    need: str | None
    reason: str | None
    budget: tuple[str, datetime] | None


def _list(value: JsonValue) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def ref_href(slug: str, ref: str) -> str:
    """Ссылка на объект по ref RFC 39 (``question:Q-001``); ``""`` — у объекта нет страницы."""
    # url: ref приходит из корпуса и может нести javascript: — ссылка только внутренняя.
    return "" if ref.startswith("url:") else relations.href(slug, ref)


def evidence_index(slug: str, messages: Iterable[AssistMessage]) -> dict[str, JsonObject]:
    """Цитаты сессии по id (``E1``) со ссылкой на источник."""
    return {
        str(e["id"]): {**e, "href": ref_href(slug, str(e.get("ref", "")))}
        for m in messages
        if m.kind is AssistMessageKind.EVIDENCE and isinstance(m.payload, list)
        for e in m.payload
        if isinstance(e, dict) and "id" in e
    }


def message_view(
    msg: AssistMessage,
    slug: str,
    evidence: dict[str, JsonObject],
    cards: dict[str, ProposalCard],
    *,
    can_generate: bool = False,
) -> MessageView:
    """Реплика → аргументы ``ui.thread_message``; цитаты — через индекс evidence сессии.

    ``can_generate`` — у замечания кнопка «Сгенерировать правку» (уровень draft и операции).
    """
    kind = msg.kind.value
    payload = msg.payload if isinstance(msg.payload, dict) else {}
    selection = payload.get("selection")
    view: MessageView = {
        "seq": msg.seq, "role": msg.role.value, "kind": kind, "author": msg.author,
        "when": msg.created_at, "assumptions": payload.get("assumptions") or (), "blocks": [],
        "options": list(enumerate(_list(payload.get("options")))) if kind == "clarify" else None,
        # выделение страницы, с которым ушла реплика (ASI-053/067)
        "quote": selection.get("text") if isinstance(selection, dict) else None,
    }  # fmt: skip
    if kind == "step":
        view["line"] = f"прочитано: {msg.body}"
    elif kind == "remark":
        ref = str(payload.get("ref") or "")
        severity = str(payload.get("severity") or "info")
        view["remark"] = {
            "tone": _REMARK_TONE.get(severity, "info"),
            "text": msg.body,
            "ref": ref,
            "ref_kind": ref.partition(":")[0],
            "href": ref_href(slug, ref) if ref else "",
            "rule": payload.get("rule"),  # есть только у детерминированных (ASI-078)
            "cites": [evidence[c] for c in map(str, _list(payload.get("cites"))) if c in evidence],
            "can_generate": can_generate,
        }
    elif kind == "proposal" and str(payload.get("approval_id")) in cards:
        view["proposal"] = cards[str(payload["approval_id"])]
    elif kind in _STUB_KINDS:
        view["line"] = f"{kind} {payload.get('approval_id') or msg.seq}"
    elif isinstance(payload.get("blocks"), list):
        view["blocks"] = [
            {
                "html": render_markdown(str(b.get("text", ""))),
                "confirmed": bool(b.get("confirmed")),
                "cites": [evidence[c] for c in map(str, _list(b.get("cites"))) if c in evidence],
            }
            for b in _list(payload["blocks"])
            if isinstance(b, dict)
        ]
    else:
        view["blocks"] = [{"html": render_markdown(msg.body), "confirmed": None, "cites": []}]
    return view


def _adr_draft(slug: str, a: approval_service.Approval) -> AdrDraft:
    """Ожидающее ``adr_create`` → карточка «Черновик ассистента»: тело ADR markdown'ом."""
    raw_args, raw_extra = a.payload.get("args"), a.payload.get("extra")
    args = raw_args if isinstance(raw_args, dict) else {}
    extra = raw_extra if isinstance(raw_extra, dict) else {}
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
    request: Request, session: Session, pid: ProjectId, slug: str, qid: str
) -> QuestionAssistView:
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
    request: Request, session: Session, pid: ProjectId, slug: str, kind: str, ref: str
) -> list[AssistSession]:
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


def budget_out(session: Session, pid: ProjectId, cfg: Config) -> tuple[str, datetime] | None:
    """Исчерпан суточный лимит хода — ``(область, время сброса)``; та же проверка, что у хода.

    Без привязки автор хода — всегда веб-автор; с привязкой квоту ведёт member.
    """
    left = budget_left(
        session, pid, caller=replace(policy.caller_for_read(), author=AUTHOR), cfg=cfg
    )
    scope = left.scope_below(cfg.assist.budget.reserve)
    return None if scope is None else (_SCOPE_LABEL[scope], left.resets_at)


def page_action(
    request: Request, session: Session, pid: ProjectId, slug: str, kind: str, ref: str, name: str
) -> PageAction | None:
    """Быстрое действие линзы кнопкой на странице предмета (ASI-062, §16.6).

    ``None`` — блока нет: ассистент off, роль не пускает или действия нет. Уровень ниже
    нужного — ``need`` (пояснение со ссылкой на настройки); LLM или лимит — ``reason``
    (кнопка выключена), как композер панели (ASI-060).
    """
    if not assist_ui(slug).enabled:
        return None
    cfg = get_config()
    try:
        with identity_scope(request, slug):
            lens, info = resolve_target(session, pid, TargetRef(kind, ref))
            action = next((a for a in lens.actions if a.name == name), None)
            if action is None:
                return None
            try:
                ops = policy.authorize(
                    session, pid, caller=policy.caller_for_read(), action="turn", lens=lens,
                    mode=action.mode, question_owner=question_owner(session, pid, lens.name, info),
                    cfg=cfg,
                ).ops  # fmt: skip
            except AssistAccessError as exc:
                if exc.required not in {lvl.value for lvl in AssistAccessLevel}:
                    return None  # роль, а не уровень
                return {"action": action, "need": exc.required, "reason": None, "budget": None}
            if action.op is not None and action.op not in ops:
                return None
            reason = None if llm_gateway.is_available(cfg) else LLM_OFF
            budget = None if reason else budget_out(session, pid, cfg)
    except AssistError, AccessDeniedError:
        return None
    return {"action": action, "need": None, "reason": reason, "budget": budget}
