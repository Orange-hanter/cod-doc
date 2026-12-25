"""ASI-049 (RFC 37 §16, §22.3): панель ассистента — пробелы, ход, лента, отмена.

Routes:
- ``GET  /p/{slug}/assist?kind=&ref=&status=``                — список сессий (ASI-050).
- ``GET  /p/{slug}/assist/new?kind=&ref=&screen=``            — первая реплика без JS (ASI-050).
- ``GET  /p/{slug}/assist/{sid}``                             — страница сессии (ASI-050).
- ``GET  /p/{slug}/assist/panel?kind=&ref=&screen=&anchor=``  — фрагмент панели; сессию не создаёт.
- ``GET  /p/{slug}/assist/gaps?kind=&ref=``                   — счётчик пробелов для кнопки вызова.
- ``POST /p/{slug}/assist/turn``                              — ход; без HTMX — 303 на страницу сессии.
- ``GET  /p/{slug}/assist/{sid}/messages?after=``             — новые реплики (OOB) + ``#assist-live``.
- ``POST /p/{slug}/assist/{sid}/turns/{turn_no}/cancel``      — флаг отмены + ``#assist-live``.
- ``GET  /p/{slug}/assist/{sid}/turns/{turn_no}/stream``      — блоки ответа хода, SSE (ASI-083).
- ``POST /p/{slug}/assist/{sid}/context`` (``add``, ``remove``) — чипы контекста (ASI-051).
- ``GET  /p/{slug}/assist/attach?q=&sid=``                    — поиск «приложить» (ASI-051).
- ``POST /p/{slug}/assist/{sid}/close``                       — итог и закрытие → панель (ASI-051).
- ``GET  /p/{slug}/assist/{sid}/proposals/{id}``              — карточка предложения (ASI-055).
- ``POST /p/{slug}/assist/{sid}/proposals/{id}/apply|deny``   — решение; без HTMX — 303 на сессию.
- ``GET|POST /p/{slug}/assist/{sid}/proposals/{id}/edit``     — правка аргументов и применение.

Каждый вызов сервиса — внутри ``identity_scope``: роль, уровень и автор проверяются
так же, как на MCP/CLI. htmx не вставляет ответы 4xx, поэтому ожидаемые состояния
(занято, бюджет, LLM, приватность, закрыта) уходят HTMX-запросу кодом 200 с
заголовком ``X-Assist-State`` (§22.3).
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from typing import TYPE_CHECKING, Annotated, Final, Protocol, TypedDict
from urllib.parse import urlencode

import anyio.to_thread
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from fastapi.routing import APIRoute
from sqlalchemy.orm import Session

from cod_doc.api.deps import ProjectDb, get_config, session_factory_for_slug
from cod_doc.api.web._author import web_author
from cod_doc.api.web.assist_identity import identity_scope
from cod_doc.api.web.assist_ui import SCREEN_ASSIST, SCREEN_ASSIST_LIST, assist_target, assist_ui
from cod_doc.api.web.assist_view import (
    LLM_OFF,
    budget_out,
    evidence_index,
    message_view,
    ref_href,
)
from cod_doc.api.web.errors import ValidationWebError, WebError
from cod_doc.api.web.markdown import render_markdown
from cod_doc.api.web.pages.palette import search_groups
from cod_doc.api.web.pages.proposals import ProposalOutcome, resolve_proposal
from cod_doc.api.web.snippets import diff_lines
from cod_doc.api.web.templates_env import templates
from cod_doc.domain.entities import (
    ASSIST_AUTHOR,
    AssistAccessLevel,
    AssistMode,
    AssistSessionStatus,
    AssistTargetKind,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.services import approval_service, assist_service, curator_ops, llm_gateway
from cod_doc.services.assist_service import (
    AssistAccessError,
    AssistBudgetError,
    AssistBusyError,
    AssistDisabledError,
    AssistError,
    AssistLLMUnavailableError,
    AssistPrivacyError,
    AssistSessionClosedError,
    AssistTargetError,
    TargetRef,
    background,
    policy,
    streaming,
)
from cod_doc.services.assist_service.lenses import (
    LENSES,
    Lens,
    QuickAction,
    TargetInfo,
    has_checks,
    ops_for,
    resolve_target,
)
from cod_doc.services.assist_service.turns import check_ref, question_owner
from cod_doc.services.project_lookup import find_project_id
from cod_doc.services.request_identity import AccessDeniedError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
    from datetime import datetime

    from cod_doc.api.web.assist_view import MessageView, ProposalCard
    from cod_doc.config import Config
    from cod_doc.domain.entities import AssistSession, AssistTurn
    from cod_doc.domain.json_types import JsonObject
    from cod_doc.services.assist_service import SessionView
    from cod_doc.services.assist_service.gaps import Gap
    from cod_doc.services.assist_service.protocol import StreamEvent

#: Ответ HTMX-запросу при выключенном ассистенте: htmx не вставляет 4xx, опрос
#: ``#assist-live`` шёл бы вечно; ``HX-Reswap: none`` + OOB очищает док (cod_doc_app.js).
_OFF_HTMX: Final = '<div id="assist-dock" hx-swap-oob="true"></div>'


class _EnabledRoute(APIRoute):
    """Маршрут модуля отвечает 404, пока ассистент проекта выключен (§10, ASI-060).

    Класс маршрута, а не ``Depends``: зависимость не может вернуть HTML-тело с OOB.
    Покрывает каждый маршрут роутера, включая будущие. Сервис дублирует отказ
    (``AssistDisabledError``) — на случай смены уровня другим процессом в пределах TTL.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[object, None, Response]]:
        handler = super().get_route_handler()

        async def guarded(request: Request) -> Response:
            # Промах кэша читает БД: в поток, не в цикл событий.
            ui = await anyio.to_thread.run_sync(assist_ui, request.path_params["slug"])
            if not ui.enabled:
                if _htmx(request):
                    return HTMLResponse(_OFF_HTMX, 404, headers={"HX-Reswap": "none"})
                raise HTTPException(404, "ассистент выключен")
            return await handler(request)

        return guarded


router = APIRouter(route_class=_EnabledRoute)

_TARGET_KINDS: Final = frozenset(k.value for k in AssistTargetKind)
_MODES = (("discuss", "Обсудить"), ("generate", "Сгенерировать"), ("check", "Проверить"))
_HIDDEN_KINDS = frozenset({"evidence"})
_EXPECTED = (AssistError, llm_gateway.LLMUnavailableError, AccessDeniedError, ValueError)
LIST_LIMIT: Final = 50
#: Тишина потока хода, после которой уходит пинг и проверяется разрыв клиента (ASI-083).
SSE_PING_S: Final = 15.0
# shortcut: счётчики фильтров считаются по 1000 последних сессий; точный счёт — отдельным
# запросом сервиса, когда у проекта их станет больше.
_COUNT_CAP: Final = 1000
_ATTACH_HINT: Final = "Найдите документ, задачу, ADR, вопрос или историю"
#: Вид хита FTS → вид ref RFC 39; прочие совпадают.
_REF_KIND: Final = {"doc": "document"}
_STATUS_LABEL: Final = {"open": "открыты", "closed": "закрыты", "abandoned": "брошены"}
#: Реплика кнопки «Разобрать» карточки пробелов (ASI-056).
GAPS_DEFAULT_TEXT: Final = "Закрой эти пробелы: найди недостающее в корпусе или спроси."


def _htmx(request: Request) -> bool:
    return request.headers.get("HX-Request", "").lower() == "true"


#: Поля аргументов, которые человек правит перед применением (ASI-055); предмет правки
#: (``CuratorOp.subject_keys``) сюда не входит. Операции вне таблицы «Править» не получают.
_EDITABLE_ARGS: Final[dict[str, tuple[str, ...]]] = {
    "section_patch": ("new_body",),
    "section_add": ("heading", "body"),
    "question_update": ("context", "question", "owner"),
    "question_option_add": ("title", "body"),
    "question_option_update": ("title", "body"),
    "question_answer": ("resolution",),
    "adr_create": ("title", "context", "decision", "alternatives", "consequences"),
    "adr_update": ("title", "context", "decision", "alternatives", "consequences"),
    "task_create": ("title", "description", "acceptance"),
    "task_update": ("description", "acceptance"),
}
#: Статус approval → состояние ``ui.diff_card``.
_CARD_STATE: Final = {
    "pending": "pending",
    "approved": "applied",
    "denied": "denied",
    "expired": "expired",
    "cancelled": "superseded",
}


def _sub_dict(payload: Mapping[str, object], key: str) -> JsonObject:
    """Вложенный объект payload'а approval; не объект — пусто."""
    raw = payload.get(key)
    return dict(raw) if isinstance(raw, dict) else {}


def _editable(op: str, args: Mapping[str, object]) -> list[tuple[str, str]]:
    """Редактируемые поля предложения: только заданные в нём строки."""
    return [(k, value) for k in _EDITABLE_ARGS.get(op, ()) if isinstance(value := args.get(k), str)]


def _proposal_card(slug: str, a: approval_service.Approval) -> ProposalCard:
    """Approval ``doc_patch`` ассистента → контекст ``_frag/assist_proposal.html``."""
    p = a.payload
    extra = _sub_dict(p, "extra")
    op = str(p.get("op", ""))
    args = _sub_dict(p, "applied_args") or _sub_dict(p, "args")
    cop = curator_ops.CURATOR_OPS.get(op)
    subject = " · ".join(str(args[k]) for k in (cop.subject_keys if cop else ()) if k in args)
    sid = str(extra.get("session_id", ""))
    return {
        "id": a.approval_id,
        "sid": sid,
        "base": f"/p/{slug}/assist/{sid}/proposals/{a.approval_id}",
        "op": op,
        "title": subject or str(args.get("title") or op),
        "diff_lines": diff_lines(str(p.get("applied_diff") or p.get("diff") or "")),
        "state": _CARD_STATE.get(a.status, "pending"),
        "rationale": str(p.get("rationale") or ""),
        "basis": extra.get("basis") or [],
        "dropped": extra.get("dropped_blocks") or [],
        "resolved_by": a.resolved_by,
        "comment": a.decision_comment,
        "editable": bool(_editable(op, _sub_dict(p, "args"))),
        # ASI-063: section_patch закроет учтённые комментарии при применении
        "closes": len(ids) if isinstance(ids := args.get("comment_ids"), list) else 0,
    }


def _feed_context(
    session: Session, pid: ProjectId, slug: str, view: SessionView | None, after: int, *,
    steps: bool = False,
) -> FeedContext:  # fmt: skip
    """Реплики после ``after`` и состояние ``#assist-live``; предложения — карточками.

    Зовётся внутри ``identity_scope``: кнопку «Сгенерировать правку» решают права
    вызывающего.
    """
    messages = view.messages if view is not None else ()
    remarks = any(m.seq > after and m.kind.value == "remark" for m in messages)
    can_generate = remarks and view is not None and _can_generate(session, pid, view)
    cards = {
        a.approval_id: _proposal_card(slug, a)
        for m in messages
        if m.seq > after and m.kind.value == "proposal" and isinstance(m.payload, dict)
        if (a := approval_service.get(session, pid, str(m.payload.get("approval_id")))) is not None
    }
    evidence = evidence_index(slug, messages)
    new = [
        message_view(m, slug, evidence, cards, can_generate=can_generate)
        for m in messages
        if m.seq > after and m.kind.value not in _HIDDEN_KINDS
    ]
    return {
        "slug": slug,
        "sid": view.session.session_id if view is not None else "",
        "messages": new,
        "last_seq": max([after, *(m.seq for m in messages)]),
        "active": view.active_turn if view is not None else None,
        "stream": get_config().assist.stream,  # ASI-083: data-stream-url у #assist-live
        "steps": steps,
        "notice": None,
    }


def _can_generate(session: Session, pid: ProjectId, view: SessionView) -> bool:
    """Ход generate по замечанию возможен: сессия открыта, уровень draft, операции есть."""
    if view.session.status is not AssistSessionStatus.OPEN:
        return False
    cfg = get_config()
    if policy.policy_get(session, pid, cfg=cfg).effective_level is not AssistAccessLevel.DRAFT:
        return False
    try:
        lens, info = resolve_target(session, pid, _session_target(view.session))
    except AssistError:
        return False  # предмет удалён: ход всё равно не начнётся
    owner = question_owner(session, pid, lens.name, info)
    return bool(_turn_ops(session, pid, lens, info, owner, AssistMode.GENERATE, cfg))


def _view(
    session: Session, pid: ProjectId, cfg: Config, *, sid: str = "", target: TargetRef | None = None,
    steps: bool = False, author: str | None = None,
) -> SessionView | None:  # fmt: skip
    """Сессия по ``sid`` или открытая сессия предмета; ``None`` — её нет.

    У ``project`` открытая сессия своя у автора (ASI-076): без ``author`` её нет.
    """
    caller = policy.caller_for_read()
    if not sid and target is not None:
        _lens, info = resolve_target(session, pid, target)
        if info.kind != AssistTargetKind.PROJECT:
            found = assist_service.list_sessions(
                session, pid, caller=caller, cfg=cfg, target=TargetRef(info.kind, info.ref),
                status="open", limit=1,
            )  # fmt: skip
            sid = found[0].session_id if found else ""
        elif author:
            own = policy.caller_from_request(author)
            sid = assist_service.own_project_session_id(session, pid, caller=own, cfg=cfg) or ""
    if not sid:
        return None
    return assist_service.get(session, pid, sid, caller=caller, cfg=cfg, include_steps=steps)


def _turn_ops(
    session: Session, pid: ProjectId, lens: Lens, info: TargetInfo, owner: str | None,
    mode: AssistMode, cfg: Config,
) -> tuple[str, ...] | None:  # fmt: skip
    """Операции хода ``mode`` для вызывающего; ``None`` — ход в этом режиме не разрешён."""
    try:
        allowed = policy.authorize(
            session, pid, caller=policy.caller_for_read(), action="turn", lens=lens, mode=mode,
            question_owner=owner, cfg=cfg,
        )  # fmt: skip
    except AssistAccessError, AccessDeniedError:
        return None
    return ops_for(lens, info, allowed.ops)


class FeedContext(TypedDict):
    """Контекст ``_frag/assist_messages.html``."""

    slug: str
    sid: str
    messages: list[MessageView]
    last_seq: int
    active: AssistTurn | None
    stream: bool
    steps: bool
    notice: str | None


class ContextChipView(TypedDict):
    ref: str | None
    title: str | None
    excluded: bool
    href: str
    remove_vals: str


class PanelContext(FeedContext):
    """Контекст ``_frag/assist_panel.html``."""

    target: TargetRef
    target_label: str
    target_href: str
    lens: str
    rights: str
    gaps: tuple[Gap, ...]
    context: list[ContextChipView]
    session_open: bool
    modes: list[tuple[str, str, str | None]]
    composer: str
    composer_reason: str | None
    budget: tuple[str, datetime] | None
    panel_notice: str | None
    actions: list[QuickAction]
    gaps_mode: str | None
    gaps_text: str


class _Panel(Protocol):
    def __call__(self, *, composer: str = "on", notice: str | None = None) -> PanelContext: ...


def _action_shown(a: QuickAction, ops: tuple[str, ...] | None) -> bool:
    """generate — если операция действия (или хоть одна у действия без ``op``) разрешена."""
    if ops is None:
        return False
    if a.mode is not AssistMode.GENERATE:
        return True
    return a.op in ops if a.op is not None else bool(ops)


def _panel_context(
    session: Session, pid: ProjectId, slug: str, target: TargetRef, cfg: Config, *,
    steps: bool = False, composer: str = "on", notice: str | None = None, sid: str = "",
    author: str | None = None,
) -> PanelContext:  # fmt: skip
    """Контекст ``_frag/assist_panel.html``; ``composer``: on | disabled | off.

    ``sid`` — эта сессия (страница сессии), иначе открытая сессия предмета.
    """
    policy.authorize(session, pid, caller=policy.caller_for_read(), action="gaps", cfg=cfg)
    lens, info = resolve_target(session, pid, target)
    card = assist_service.gaps(session, pid, target)
    view = _view(session, pid, cfg, sid=sid, target=target, steps=steps, author=author)
    level = policy.policy_get(session, pid, cfg=cfg).effective_level
    draft = level is AssistAccessLevel.DRAFT
    if composer == "on" and not llm_gateway.is_available(cfg):
        composer = "disabled"
    reason = LLM_OFF if composer == "disabled" else None
    budget = budget_out(session, pid, cfg) if composer == "on" else None
    if budget is not None:
        composer = "disabled"
    owner = question_owner(session, pid, lens.name, info)
    ops = {m: _turn_ops(session, pid, lens, info, owner, m, cfg) for m in AssistMode}
    gaps_mode = "generate" if ops[AssistMode.GENERATE] else "discuss"
    ctx = _feed_context(session, pid, slug, view, 0, steps=steps)
    return {
        **ctx,
        "target": target,
        "target_label": _target_label(lens.name, info, target),
        "target_href": ref_href(slug, info.graph_ref or ""),
        "lens": lens.name,
        "rights": "draft" if draft else "read-only",
        "gaps": card.gaps,
        "context": [
            {
                "ref": c.ref,
                "title": c.title,
                "excluded": c.excluded,
                "href": ref_href(slug, c.ref or ""),
                # str, не Markup из `| tojson`: xmlattr экранирует только str, а кавычки
                # JSON закрыли бы атрибут.
                "remove_vals": json.dumps({"remove": c.ref}, ensure_ascii=False),
            }
            for c in (view.context if view else ())
            if c.source != "target"
        ],
        "session_open": view is not None and view.session.status is AssistSessionStatus.OPEN,
        "modes": [(v, label, _mode_hint(v, lens, ops, draft)) for v, label in _MODES],
        "composer": composer,
        "composer_reason": reason,
        "budget": budget,  # (область, время сброса) — причина собирается в шаблоне
        "panel_notice": notice,
        # Быстрые действия и «Разобрать» (ASI-056) — формы того же POST /assist/turn.
        "actions": [a for a in lens.actions if _action_shown(a, ops[a.mode])],
        "gaps_mode": gaps_mode if ops[AssistMode(gaps_mode)] is not None else None,
        "gaps_text": GAPS_DEFAULT_TEXT,
    }


def _target_label(lens: str, info: TargetInfo, target: TargetRef) -> str:
    """Чип предмета: у project — экран вопроса; у находки ref — uid, человеку он ни о чём —
    заголовок (ASI-073); выделение в секции — ``doc_key#anchor`` (ASI-053)."""
    if lens == "project":
        return f"Проект · {target.screen}" if target.screen else "Проект"
    label = info.title if lens == "finding" else info.ref or info.title
    return label + (f"#{target.anchor}" if target.anchor else "")


def _mode_hint(
    mode: str, lens: Lens, ops: dict[AssistMode, tuple[str, ...] | None], draft: bool
) -> str | None:
    """Почему режим композера отключён; ``None`` — доступен."""
    if mode == "generate":
        return None if draft else "нужен уровень draft"
    if mode == "check":
        if not has_checks(lens):
            return f"У линзы {lens.name} нет правил проверки"
        if ops[AssistMode.CHECK] is None:  # §15.1: check — writer+, responder на вопросе
            return "Проверка доступна роли writer и выше"
    return None


def _quick_action(kind: str, name: str) -> QuickAction:
    lens = LENSES.get(kind)
    found = next((a for a in lens.actions if a.name == name), None) if lens else None
    if found is None:
        raise ValidationWebError(f"нет быстрого действия {name!r} у линзы {kind!r}")
    return found


def _session_target(s: AssistSession) -> TargetRef:
    return TargetRef(s.target_kind.value, s.target_ref)


def _target(
    kind: str, ref: str, screen: str = "", anchor: str = "", selection: str = "", filters: str = ""
) -> TargetRef:
    return TargetRef(
        kind, ref, screen=screen or None, anchor=anchor or None, selection=selection or None,
        filters=filters or None,
    )  # fmt: skip


def _fragment(
    request: Request, name: str, ctx: Mapping[str, object], **headers: str
) -> HTMLResponse:
    response = templates.TemplateResponse(request, name, dict(ctx))
    response.headers.update(headers)
    return response


def _state_response(
    request: Request,
    exc: Exception,
    *,
    feed: Callable[[], FeedContext] | None = None,
    panel: _Panel | None = None,
    back: str = "",
) -> Response:
    """Ошибка ассистента → ответ; одна таблица на все маршруты (§22.3).

    404/403/400 — исключением (``WebError`` ложится алертом OOB). Ожидаемые состояния
    HTMX-запросу — 200 с ``X-Assist-State``; ``feed``/``panel`` строят контекст
    фрагмента, ``back`` — адрес 303 для запроса без HTMX.
    """
    htmx = _htmx(request)
    if isinstance(exc, AssistDisabledError | AssistTargetError):
        raise HTTPException(404, str(exc) or "ассистент выключен") from exc
    if isinstance(exc, AssistAccessError | AccessDeniedError):
        if htmx:
            raise WebError(f"Нет доступа: {exc}", status_code=403) from exc
        raise HTTPException(403, str(exc)) from exc
    if isinstance(exc, AssistBusyError) and not htmx:
        raise HTTPException(409, str(exc)) from exc
    if isinstance(exc, ValueError):
        raise ValidationWebError(str(exc)) from exc
    if not htmx:
        sep = "&" if "?" in back else "?"
        return RedirectResponse(f"{back}{sep}{urlencode({'error': str(exc)})}", status_code=303)
    if isinstance(exc, AssistBusyError | AssistBudgetError) and feed is not None:
        ctx = feed()
        if isinstance(exc, AssistBudgetError):
            resets = exc.resets_at.strftime("%Y-%m-%d %H:%M UTC") if exc.resets_at else "—"
            ctx["notice"] = f"Исчерпан лимит токенов ({exc.scope}); сброс: {resets}"
        state = "busy" if isinstance(exc, AssistBusyError) else "budget"
        return _fragment(request, "_frag/assist_messages.html", ctx, **{"X-Assist-State": state})
    if panel is None:
        raise WebError(str(exc), status_code=500) from exc
    if isinstance(exc, AssistPrivacyError):
        ctx, state = panel(composer="off", notice=f"Предмет закрыт от LLM: {exc.reason}"), "privacy"
    elif isinstance(exc, AssistLLMUnavailableError | llm_gateway.LLMUnavailableError):
        ctx, state = panel(composer="disabled"), "llm"
    else:  # закрыта (или занята при закрытии): панель предмета заново
        ctx = panel(notice=str(exc))
        state = "busy" if isinstance(exc, AssistBusyError) else "closed"
    return _fragment(
        request, "_frag/assist_panel.html", ctx,
        **{"X-Assist-State": state, "HX-Retarget": "#assist-panel", "HX-Reswap": "outerHTML"},
    )  # fmt: skip


# --------------------------------------------------------------------------- #
# Маршруты: литералы `new`/`panel`/`gaps`/`turn` раньше `{sid}`.
# --------------------------------------------------------------------------- #


@router.get("/p/{slug}/assist", response_class=HTMLResponse)
def assist_list(
    request: Request,
    slug: str,
    db: ProjectDb,
    kind: str = "",
    ref: str = "",
    status: str = "",
) -> Response:
    session, pid = db
    target = TargetRef(kind, ref) if kind and ref else None
    try:
        with identity_scope(request, slug):
            rows = assist_service.list_sessions(
                session, pid, caller=policy.caller_for_read(), cfg=get_config(), target=target,
                limit=_COUNT_CAP,
            )  # fmt: skip
    except _EXPECTED as exc:
        return _state_response(request, exc)
    counts = Counter(r.status.value for r in rows)
    shown = [r for r in rows if not status or r.status.value == status][:LIST_LIMIT]
    groups = [
        (_STATUS_LABEL[st.value], [r for r in shown if r.status is st])
        for st in AssistSessionStatus
    ]
    filters = [("", "все", len(rows))] + [
        (st.value, _STATUS_LABEL[st.value], counts[st.value]) for st in AssistSessionStatus
    ]
    ctx = {
        "slug": slug, "kind": kind, "ref": ref, "status": status, "filters": filters,
        "groups": [(title, g) for title, g in groups if g],
        "assist_target": assist_target(screen=SCREEN_ASSIST_LIST),
    }  # fmt: skip
    return templates.TemplateResponse(request, "project/assist_list.html", ctx)


@router.get("/p/{slug}/assist/new", response_class=HTMLResponse)
def assist_new(
    request: Request,
    slug: str,
    db: ProjectDb,
    kind: str = "",
    ref: str = "",
    screen: str = "",
    filters: str = "",
    error: str = "",
) -> Response:
    """Форма первой реплики; у предмета уже есть открытая сессия — 303 на её страницу."""
    session, pid = db
    target = _target(kind, ref, screen, filters=filters)
    try:
        with identity_scope(request, slug):
            ctx = _panel_context(
                session, pid, slug, target, get_config(), author=web_author(request)
            )
    except _EXPECTED as exc:
        return _state_response(request, exc)
    if ctx["sid"]:
        query = f"?{urlencode({'error': error})}" if error else ""
        return RedirectResponse(f"/p/{slug}/assist/{ctx['sid']}{query}", status_code=303)
    page: dict[str, object] = {**ctx,
        "assist_session": None, "error": error, "assist_target": assist_target(screen=SCREEN_ASSIST)
    }  # fmt: skip
    return templates.TemplateResponse(request, "project/assist_session.html", page)


@router.get("/p/{slug}/assist/panel", response_class=HTMLResponse)
def assist_panel(
    request: Request,
    slug: str,
    db: ProjectDb,
    kind: str = "",
    ref: str = "",
    screen: str = "",
    anchor: str = "",
    selection: str = "",
    filters: str = "",
    steps: bool = False,
) -> Response:
    session, pid = db
    if kind in _TARGET_KINDS and kind not in LENSES:  # вид предмета известен, линзы ещё нет
        return _fragment(request, "_frag/assist_panel_stub.html", {"slug": slug})
    target = _target(kind, ref, screen, anchor, selection, filters)
    try:
        with identity_scope(request, slug):
            ctx = _panel_context(
                session, pid, slug, target, get_config(), steps=steps, author=web_author(request)
            )
    except _EXPECTED as exc:
        return _state_response(request, exc)
    return _fragment(request, "_frag/assist_panel.html", ctx)


@router.get("/p/{slug}/assist/gaps", response_class=HTMLResponse)
def assist_gaps(
    request: Request,
    slug: str,
    db: ProjectDb,
    kind: str = "",
    ref: str = "",
) -> Response:
    session, pid = db
    cfg = get_config()
    try:
        with identity_scope(request, slug):
            policy.authorize(session, pid, caller=policy.caller_for_read(), action="gaps", cfg=cfg)
            card = assist_service.gaps(session, pid, _target(kind, ref))
    except _EXPECTED as exc:
        return _state_response(request, exc)
    return _fragment(request, "_frag/assist_gaps.html", {"gaps": card.gaps})


@router.get("/p/{slug}/assist/attach", response_class=HTMLResponse)
def assist_attach(
    request: Request,
    slug: str,
    db: ProjectDb,
    q: str = "",
    sid: str = "",
) -> Response:
    """Поиск «приложить»: хиты палитры с ``data-ref``; закрытое от LLM не показывается."""
    session, pid = db
    cfg = get_config()
    try:
        with identity_scope(request, slug):
            policy.authorize(session, pid, caller=policy.caller_for_read(), action="gaps", cfg=cfg)
    except _EXPECTED as exc:
        return _state_response(request, exc)
    groups, hint = search_groups(slug, q) if q.strip() else ([], _ATTACH_HINT)
    for g in groups:
        refs = (f"{_REF_KIND.get(i['kind'], i['kind'])}:{i['ref']}" for i in g["items"])
        g["items"] = [
            i | {"ref": ref}
            for i, ref in zip(g["items"], refs, strict=True)
            if not _closed(session, pid, ref, cfg)
        ]
    ctx = {"slug": slug, "sid": sid, "hint": hint, "groups": [g for g in groups if g["items"]]}
    return _fragment(request, "_frag/assist_attach.html", ctx)


def _closed(session: Session, pid: ProjectId, ref: str, cfg: Config) -> bool:
    try:
        check_ref(session, pid, ref, cfg)
    except AssistPrivacyError:
        return True
    return False


@router.post("/p/{slug}/assist/turn", response_class=HTMLResponse)
async def assist_turn(
    request: Request,
    slug: str,
    kind: Annotated[str, Form()] = "",
    ref: Annotated[str, Form()] = "",
    sid: Annotated[str, Form()] = "",
    mode: Annotated[str, Form()] = "discuss",
    text: Annotated[str, Form()] = "",
    reply_to: Annotated[str, Form()] = "",
    selection: Annotated[str, Form()] = "",
    anchor: Annotated[str, Form()] = "",
    option: Annotated[str, Form()] = "",
    after: Annotated[int, Form()] = 0,
    context: Annotated[list[str] | None, Form()] = None,
    action: Annotated[str, Form()] = "",
    intent: Annotated[str, Form()] = "",
    plan_scope: Annotated[str, Form()] = "",
    screen: Annotated[str, Form()] = "",
    filters: Annotated[str, Form()] = "",
) -> Response:
    """Постановка хода в потоке, исполнение — фоновой задачей вне привязки (§15.5).

    ``action`` — быстрое действие линзы предмета (кнопка на странице, ASI-062): реплика и
    режим берутся из реестра, ``plan_scope`` и ``intent`` дописываются к реплике.
    """
    factory = session_factory_for_slug(slug)
    cfg = get_config()
    target = _target(kind, ref, screen, anchor, selection, filters)
    if action:
        quick = _quick_action(kind, action)
        mode = quick.mode.value
        extra = (("План", plan_scope.strip()), ("Намерение", intent.strip()))
        text = quick.text + "".join(f"\n{label}: {value}" for label, value in extra if value)
    new_page = f"/p/{slug}/assist/new?{urlencode({'kind': kind, 'ref': ref})}"

    def start() -> tuple[Response, ProjectId, assist_service.TurnTicket | None]:
        with factory() as s:
            pid = find_project_id(s, slug)
            if pid is None:
                raise HTTPException(404, f"Проект не найден в БД: {slug}")

            def feed() -> FeedContext:
                with identity_scope(request, slug):
                    view = _view(s, pid, cfg, sid=sid, target=target, author=web_author(request))
                    return _feed_context(s, pid, slug, view, after)

            def panel(*, composer: str = "on", notice: str | None = None) -> PanelContext:
                with identity_scope(request, slug):
                    return _panel_context(
                        s,
                        pid,
                        slug,
                        target,
                        cfg,
                        author=web_author(request),
                        composer=composer,
                        notice=notice,
                    )

            try:
                with identity_scope(request, slug):
                    ticket = assist_service.turn_start(
                        s, pid, text=text, mode=AssistMode(mode),
                        caller=policy.caller_from_request(web_author(request)),
                        session_id=sid or None, target=None if sid else target,
                        reply_to=int(reply_to) if reply_to else None,
                        option=int(option) if option else None, cfg=cfg,
                    )  # fmt: skip
                    if context and ticket.created_session:  # «приложить» до первого хода (ASI-053)
                        assist_service.context_set(
                            s, pid, ticket.session_id, cfg=cfg, add=context,
                            caller=policy.caller_from_request(web_author(request)),
                        )  # fmt: skip
                s.commit()
            except _EXPECTED as exc:
                s.rollback()
                closed = isinstance(exc, AssistSessionClosedError) or not sid
                back = new_page if closed else f"/p/{slug}/assist/{sid}"
                return _state_response(request, exc, feed=feed, panel=panel, back=back), pid, None
            if not _htmx(request):
                return RedirectResponse(f"/p/{slug}/assist/{ticket.session_id}", 303), pid, ticket
            with identity_scope(request, slug):
                view = _view(s, pid, cfg, sid=ticket.session_id)
                ctx = _feed_context(s, pid, slug, view, after)
            return _fragment(request, "_frag/assist_messages.html", ctx), pid, ticket

    response, pid, ticket = await anyio.to_thread.run_sync(start)
    if ticket is not None:
        # Вне identity_scope: фоновый ход пишет от agent:assist под suspended() (§15.5).
        background.spawn(
            assist_service.turn_run(
                factory, pid, ticket.turn_id, adapter=llm_gateway.adapter_from_config(cfg), cfg=cfg
            ),
            name=f"assist-turn-{slug}/{ticket.session_id}/{ticket.turn_no}",
        )
    return response


@router.get("/p/{slug}/assist/{sid}/messages", response_class=HTMLResponse)
def assist_messages(
    request: Request,
    slug: str,
    sid: str,
    db: ProjectDb,
    after: int = 0,
    steps: bool = False,
) -> Response:
    session, pid = db
    try:
        with identity_scope(request, slug):
            view = _view(session, pid, get_config(), sid=sid, steps=steps)
            ctx = _feed_context(session, pid, slug, view, after, steps=steps)
    except _EXPECTED as exc:
        return _state_response(request, exc)
    return _fragment(request, "_frag/assist_messages.html", ctx)


@router.post("/p/{slug}/assist/{sid}/turns/{turn_no}/cancel", response_class=HTMLResponse)
def assist_cancel(
    request: Request,
    slug: str,
    sid: str,
    turn_no: int,
    db: ProjectDb,
    after: int = 0,
) -> Response:
    session, pid = db
    cfg = get_config()
    try:
        with identity_scope(request, slug):
            assist_service.cancel(
                session, pid, sid, turn_no,
                caller=policy.caller_from_request(web_author(request)), cfg=cfg,
            )  # fmt: skip
            session.commit()
            view = _view(session, pid, cfg, sid=sid)
            ctx = _feed_context(session, pid, slug, view, after)
    except _EXPECTED as exc:
        session.rollback()
        return _state_response(request, exc, back=f"/p/{slug}/assist/{sid}")
    if not _htmx(request):
        return RedirectResponse(f"/p/{slug}/assist/{sid}", status_code=303)
    return _fragment(request, "_frag/assist_messages.html", ctx)


def _sse(event: StreamEvent) -> str:
    """Кадр SSE; HTML блока — партиал с очищенным ``render_markdown``, остальное — автоэскейп."""
    data: dict[str, int | str] = {"index": event.index}
    if event.kind == "block":
        data["html"] = templates.get_template("_frag/assist_stream_block.html").render(
            html=render_markdown(event.text), cites=event.cites, confirmed=event.confirmed
        )
    return f"event: {event.kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


async def _sse_events(request: Request, key: streaming.TurnKey | None) -> AsyncIterator[str]:
    """Блоки хода до его завершения, затем ``done``.

    Ждать только событие нельзя (урок ADO-194): ход идёт минутами, а разрыв клиента
    при ASGI 2.4 сюда не доходит. Тишина ``SSE_PING_S`` — комментарий-пинг и проверка
    разрыва; ушедший клиент снимает подписку сам, не дожидаясь конца хода.
    """
    if key is not None:
        async with streaming.subscribe(key) as sub:
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(anext(sub), SSE_PING_S)
                except StopAsyncIteration:
                    break
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield _sse(event)
    yield "event: done\ndata: {}\n\n"


@router.get("/p/{slug}/assist/{sid}/turns/{turn_no}/stream")
async def assist_turn_stream(request: Request, slug: str, sid: str, turn_no: int) -> Response:
    """ASI-083: блоки ответа идущего хода (SSE). Доступ — тот же ``_view``, что у ленты.

    Поток — только автору хода; прочим, ходу без концентратора в этом процессе (MCP, CLI)
    и завершённому ходу — сразу ``done``: итог приходит лентой (WS, опрос).
    """
    cfg = get_config()
    if not cfg.assist.stream:
        return Response(status_code=204)

    def find() -> Response | streaming.TurnKey | None:
        with session_factory_for_slug(slug)() as s:
            pid = find_project_id(s, slug)
            if pid is None:
                raise HTTPException(404, f"Проект не найден в БД: {slug}")
            try:
                with identity_scope(request, slug):
                    view = _view(s, pid, cfg, sid=sid)
                    author = web_author(request)
            except _EXPECTED as exc:
                return _state_response(request, exc)
        active = view.active_turn if view is not None else None
        if active is None or active.turn_no != turn_no or active.requested_by != author:
            return None
        return pid, active.row_id

    found = await anyio.to_thread.run_sync(find)
    if isinstance(found, Response):
        return found
    return StreamingResponse(
        _sse_events(request, found),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/p/{slug}/assist/{sid}/context", response_class=HTMLResponse)
def assist_context(
    request: Request,
    slug: str,
    sid: str,
    db: ProjectDb,
    add: Annotated[list[str] | None, Form()] = None,
    remove: Annotated[list[str] | None, Form()] = None,
) -> Response:
    """Чипы контекста; пока идёт ход — набор не меняется (200 + ``X-Assist-State: busy``)."""
    session, pid = db
    cfg = get_config()
    try:
        with identity_scope(request, slug):
            view = assist_service.get(session, pid, sid, caller=policy.caller_for_read(), cfg=cfg)
            busy = view.active_turn is not None
            if not busy:
                try:
                    assist_service.context_set(
                        session, pid, sid, caller=policy.caller_from_request(web_author(request)),
                        cfg=cfg, add=add or (), remove=remove or (),
                    )  # fmt: skip
                except (AssistTargetError, AssistPrivacyError, AssistSessionClosedError) as exc:
                    raise ValueError(str(exc)) from exc  # ошибка ввода чипа — алерт, не 404
                session.commit()
            ctx = _panel_context(session, pid, slug, _session_target(view.session), cfg, sid=sid)
    except _EXPECTED as exc:
        session.rollback()
        return _state_response(request, exc, back=f"/p/{slug}/assist/{sid}")
    headers = {"X-Assist-State": "busy"} if busy else {}
    return _fragment(request, "_frag/assist_chips.html", ctx, **headers)


def _summarize(
    slug: str, pid: ProjectId, sid: str, caller: policy.Caller, cfg: Config
) -> str | None:
    """Итог моделью lite; ``None`` — LLM не настроен или шлюз отказал (итог соберёт ``close``)."""
    try:
        adapter = llm_gateway.adapter_from_config(cfg)
    except llm_gateway.LLMUnavailableError:
        return None
    factory = session_factory_for_slug(slug)
    return asyncio.run(
        assist_service.summarize(factory, pid, sid, caller=caller, adapter=adapter, cfg=cfg)
    )


@router.post("/p/{slug}/assist/{sid}/close", response_class=HTMLResponse)
def assist_close(
    request: Request,
    slug: str,
    sid: str,
    db: ProjectDb,
) -> Response:
    """Итог моделью lite в потоке обработчика (отказ шлюза — детерминированный) и закрытие."""
    session, pid = db
    cfg = get_config()
    caller = policy.caller_from_request(web_author(request))
    target: TargetRef | None = None

    def panel(*, composer: str = "on", notice: str | None = None) -> PanelContext:
        assert target is not None
        with identity_scope(request, slug):
            return _panel_context(
                session,
                pid,
                slug,
                target,
                cfg,
                author=web_author(request),
                composer=composer,
                notice=notice,
            )

    try:
        with identity_scope(request, slug):
            view = assist_service.get(session, pid, sid, caller=policy.caller_for_read(), cfg=cfg)
            target = _session_target(view.session)
            # Снимок чтения закрыт: итог пишет расход своим соединением, иначе запись
            # закрытия упрётся в устаревший снимок SQLite.
            session.rollback()
            summary = _summarize(slug, pid, sid, caller, cfg)
            assist_service.close(session, pid, sid, caller=caller, cfg=cfg, summary=summary)
            session.commit()
            ctx = _panel_context(session, pid, slug, target, cfg, author=web_author(request))
    except _EXPECTED as exc:
        session.rollback()
        return _state_response(
            request, exc, panel=panel if target else None, back=f"/p/{slug}/assist/{sid}"
        )
    if not _htmx(request):
        return RedirectResponse(f"/p/{slug}/assist/{sid}", status_code=303)
    return _fragment(request, "_frag/assist_panel.html", ctx)


# --------------------------------------------------------------------------- #
# Предложения (ASI-055): решение — approval_service.resolve под identity_scope,
# как approval_resolve на MCP; автор ревизии — владелец веб-сессии.
# --------------------------------------------------------------------------- #

_PROPOSAL: Final = "/p/{slug}/assist/{sid}/proposals/{approval_id}"


def _own_proposal(
    session: Session, pid: ProjectId, sid: str, approval_id: str
) -> approval_service.Approval:
    """Предложение ассистента из этой сессии; чужой approval по подобранному id — 404."""
    a = approval_service.get(session, pid, approval_id)
    if (
        a is None
        or a.approval_type != approval_service.DOC_PATCH
        or a.requested_by != ASSIST_AUTHOR
        or _sub_dict(a.payload, "extra").get("session_id") != sid
    ):
        raise HTTPException(404, f"Предложение не найдено: {approval_id}")
    return a


def _proposal_response(
    request: Request, session: Session, pid: ProjectId, slug: str, sid: str, approval_id: str,
    outcome: ProposalOutcome | None = None,
) -> Response:  # fmt: skip
    """Карточка в текущем состоянии; без HTMX — 303 на страницу сессии."""
    error = outcome.error if outcome is not None else None
    if not _htmx(request):
        query = f"?{urlencode({'error': error})}" if error else ""
        return RedirectResponse(f"/p/{slug}/assist/{sid}{query}", status_code=303)
    a = _own_proposal(session, pid, sid, approval_id)
    prop = _proposal_card(slug, a)
    headers = {}
    if outcome is not None and outcome.status == "approved":
        # Страница под панелью устарела: панель предложит перезагрузку (cod_doc_assist.js).
        headers["HX-Trigger"] = json.dumps({"assist:applied": {"op": prop["op"]}})
    ctx = {"slug": slug, "sid": sid, "prop": prop, "notice": error}
    return _fragment(request, "_frag/assist_proposal.html", ctx, **headers)


def _decide(
    request: Request, session: Session, pid: ProjectId, slug: str, sid: str, approval_id: str, *,
    decision: str, comment: str | None = None, edited: dict[str, str] | None = None,
) -> Response:  # fmt: skip
    try:
        with identity_scope(request, slug):
            a = _own_proposal(session, pid, sid, approval_id)
            edited_args: JsonObject | None = None
            if edited is not None:
                args = _sub_dict(a.payload, "args")
                fields = _editable(str(a.payload.get("op", "")), args)
                edited_args = args | {k: edited[k] for k, _ in fields if k in edited}
            outcome = resolve_proposal(
                session, pid, approval_id, decision=decision, resolved_by=web_author(request),
                comment=comment, edited_args=edited_args,
            )  # fmt: skip
    except AccessDeniedError as exc:
        return _state_response(request, exc)
    return _proposal_response(request, session, pid, slug, sid, approval_id, outcome)


async def _form_fields(request: Request) -> dict[str, str]:
    """Все текстовые поля формы; переводы строк textarea — к ``\\n``."""
    form = await request.form()
    return {k: v.replace("\r\n", "\n") for k, v in form.items() if isinstance(v, str)}


@router.get(_PROPOSAL, response_class=HTMLResponse)
def assist_proposal(
    request: Request,
    slug: str,
    sid: str,
    approval_id: str,
    db: ProjectDb,
) -> Response:
    session, pid = db
    return _proposal_response(request, session, pid, slug, sid, approval_id)


@router.post(f"{_PROPOSAL}/apply", response_class=HTMLResponse)
def assist_proposal_apply(
    request: Request,
    slug: str,
    sid: str,
    approval_id: str,
    db: ProjectDb,
) -> Response:
    session, pid = db
    return _decide(request, session, pid, slug, sid, approval_id, decision="approve")


@router.post(f"{_PROPOSAL}/deny", response_class=HTMLResponse)
def assist_proposal_deny(
    request: Request,
    slug: str,
    sid: str,
    approval_id: str,
    db: ProjectDb,
    reason: Annotated[str, Form()] = "",
) -> Response:
    session, pid = db
    return _decide(
        request, session, pid, slug, sid, approval_id, decision="deny",
        comment=reason.strip() or None,
    )  # fmt: skip


@router.get(f"{_PROPOSAL}/edit", response_class=HTMLResponse)
def assist_proposal_edit_form(
    request: Request,
    slug: str,
    sid: str,
    approval_id: str,
    db: ProjectDb,
) -> Response:
    session, pid = db
    a = _own_proposal(session, pid, sid, approval_id)
    fields = _editable(str(a.payload.get("op", "")), _sub_dict(a.payload, "args"))
    if not fields:
        raise HTTPException(404, "у операции нет редактируемых полей")
    if a.status != approval_service.PENDING:
        return _proposal_response(request, session, pid, slug, sid, approval_id)
    ctx = {"slug": slug, "sid": sid, "prop": _proposal_card(slug, a), "fields": fields}
    return _fragment(request, "_frag/assist_proposal_edit.html", ctx)


@router.post(f"{_PROPOSAL}/edit", response_class=HTMLResponse)
def assist_proposal_edit(
    request: Request,
    slug: str,
    sid: str,
    approval_id: str,
    db: ProjectDb,
    form: Annotated[dict[str, str], Depends(_form_fields)],
) -> Response:
    """Одобрить с правлеными аргументами (``resolve(edited_args=…)``); предмет не меняется."""
    session, pid = db
    return _decide(request, session, pid, slug, sid, approval_id, decision="approve", edited=form)


@router.get("/p/{slug}/assist/{sid}", response_class=HTMLResponse)
def assist_session_page(
    request: Request,
    slug: str,
    sid: str,
    db: ProjectDb,
    steps: bool = False,
    error: str = "",
) -> Response:
    """Постоянная ссылка на сессию; закрытая — только чтение, с итогом."""
    session, pid = db
    cfg = get_config()
    try:
        with identity_scope(request, slug):
            row = assist_service.get(session, pid, sid, caller=policy.caller_for_read(), cfg=cfg)
            s = row.session
            is_open = s.status is AssistSessionStatus.OPEN
            ctx = _panel_context(
                session, pid, slug, _session_target(s), cfg,
                steps=steps, composer="on" if is_open else "off", sid=sid,
            )  # fmt: skip
    except _EXPECTED as exc:
        return _state_response(request, exc)
    page: dict[str, object] = {**ctx,
        "assist_session": s, "error": error, "assist_target": assist_target(screen=SCREEN_ASSIST)
    }  # fmt: skip
    return templates.TemplateResponse(request, "project/assist_session.html", page)
