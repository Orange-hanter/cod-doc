"""MCP ``assist_*``: ассистент страницы (RFC 37 §17, ASI-030, ASI-031).

Чтение без расхода LLM (профиль ``agent``): карточка пробелов, сессия, список сессий,
политика. Ход и управление (``assist_open/turn/turn_cancel/context_set/close/policy_set``) —
только standard/full; ``author`` у тех, что тратят токены (open, turn, close), обязателен.
Ошибки ассистента (``AssistError``) отдаются конвертом ``{ok: false, error: {...}}``;
ошибки доступа слоя токенов (``AccessDeniedError``, SYNC-202) — исключением, как у
остальных тулов.
"""

from __future__ import annotations

import functools
import inspect
from typing import TYPE_CHECKING, Annotated, TypedDict

from cod_doc.domain.entities import (
    AssistAccessLevel,
    AssistMode,
    AssistSessionStatus,
    AssistTargetKind,
    ContextChip,
)
from cod_doc.mcp.tools._db import require_project_id, session_factory
from cod_doc.mcp.tools._params import EMPTY_IS_NONE
from cod_doc.mcp.tools.context_tools import _envelope_error
from cod_doc.services.assist_service.serialize import (
    GapCardPayload,
    PolicyPayload,
    SessionPayload,
    SessionViewPayload,
    TicketPayload,
    TurnResultPayload,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from mcp.server.fastmcp import FastMCP

#: Подсказка и связанные тулы по коду ошибки ассистента.
_HINTS: dict[str, tuple[str, list[str]]] = {
    "assist_disabled": (
        "Ассистент выключен для проекта (access_level=off).",
        ["assist_policy_get"],
    ),
    "assist_access": ("Роль не позволяет действие над этим предметом.", ["assist_policy_get"]),
    "assist_busy": ("В сессии уже идёт ход; дождитесь его или отмените.", ["assist_get"]),
    "assist_budget": ("Лимит токенов исчерпан.", ["assist_policy_get"]),
    "assist_target": ("Предмет не найден или для него нет линзы.", []),
    "assist_llm_unavailable": ("LLM не настроен или недоступна.", []),
}
_RETRY_SAFE = frozenset({"assist_busy", "assist_llm_unavailable"})


class SessionListPayload(TypedDict):
    sessions: list[SessionPayload]


class SessionOpenedPayload(TypedDict):
    session_id: str
    created: bool


class TurnCancelPayload(TypedDict):
    session_id: str
    turn_no: int | None
    cancelled: bool


class ContextSetPayload(TypedDict):
    session_id: str
    context: list[ContextChip]


def _enveloped[**P, R](fn: Callable[P, R]) -> Callable[P, object]:
    """``AssistError``/ошибка шлюза → конверт ошибки вместо исключения."""
    from cod_doc.services.assist_service import AssistError
    from cod_doc.services.llm_gateway import LLMUnavailableError

    def fail(exc: AssistError | LLMUnavailableError) -> object:
        code = getattr(exc, "code", "assist_llm_unavailable")
        hint, related = _HINTS.get(code, (None, []))
        return {
            **_envelope_error(
                code, str(exc), hint=hint, related_tools=related, retry_safe=code in _RETRY_SAFE
            )
        }

    wrapper: Callable[P, object]
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def awrapper(*args: P.args, **kwargs: P.kwargs) -> object:
            try:
                return await fn(*args, **kwargs)
            except (AssistError, LLMUnavailableError) as exc:
                return fail(exc)

        wrapper = awrapper
    else:

        @functools.wraps(fn)
        def swrapper(*args: P.args, **kwargs: P.kwargs) -> object:
            try:
                return fn(*args, **kwargs)
            except (AssistError, LLMUnavailableError) as exc:
                return fail(exc)

        wrapper = swrapper
    # FastMCP проверяет ответ по аннотации: конверт ошибки не прошёл бы TypedDict успеха.
    wrapper.__dict__["__signature__"] = inspect.signature(fn, eval_str=True).replace(
        return_annotation=dict[str, object]
    )
    return wrapper


def register(mcp: FastMCP) -> None:
    _register_turn(mcp)

    @mcp.tool(name="assist_gaps")
    @_enveloped
    def assist_gaps(
        project: str, target_kind: AssistTargetKind, target_ref: str = ""
    ) -> GapCardPayload:
        """Gap card of a subject: rule-based findings, no LLM spend.

        ``target_kind``: question | adr | task | plan | story | finding | document | section |
        revision | project | curator_item; ``target_ref`` is its id (empty for ``project``).
        """
        from cod_doc.config import Config
        from cod_doc.infra.db import transactional
        from cod_doc.services import assist_service
        from cod_doc.services.assist_service import TargetRef, policy, serialize

        sf, _ = session_factory(project)
        with transactional(sf, commit=False) as session:
            project_id = require_project_id(session, project)
            policy.authorize(
                session, project_id, caller=policy.caller_for_read(), action="gaps",
                cfg=Config.load(),
            )  # fmt: skip
            card = assist_service.gaps(session, project_id, TargetRef(target_kind, target_ref))
            return serialize.gap_card_to_dict(card)

    @mcp.tool(name="assist_get")
    @_enveloped
    def assist_get(
        project: str, session_id: str, after_seq: int = 0, include_steps: bool = False
    ) -> SessionViewPayload:
        """Assistant session thread: messages after ``after_seq``, context chips, active turn.

        ``include_steps`` adds the model's tool-call step messages.
        """
        from cod_doc.config import Config
        from cod_doc.infra.db import transactional
        from cod_doc.services import assist_service
        from cod_doc.services.assist_service import policy, serialize

        sf, _ = session_factory(project)
        with transactional(sf, commit=False) as session:
            project_id = require_project_id(session, project)
            view = assist_service.get(
                session, project_id, session_id, caller=policy.caller_for_read(),
                cfg=Config.load(), after_seq=after_seq, include_steps=include_steps,
            )  # fmt: skip
            return serialize.view_to_dict(view)

    @mcp.tool(name="assist_list")
    @_enveloped
    def assist_list(
        project: str,
        target_kind: Annotated[AssistTargetKind | None, EMPTY_IS_NONE] = None,
        target_ref: str | None = None,
        status: AssistSessionStatus | None = None,
        author: str | None = None,
        limit: int = 20,
    ) -> SessionListPayload:
        """Assistant sessions of a project, newest first.

        Filters: subject (``target_kind`` + ``target_ref``), ``status``
        (open | closed | abandoned), ``author`` of the session.
        """
        from cod_doc.config import Config
        from cod_doc.infra.db import transactional
        from cod_doc.services import assist_service
        from cod_doc.services.assist_service import TargetRef, policy, serialize

        sf, _ = session_factory(project)
        with transactional(sf, commit=False) as session:
            project_id = require_project_id(session, project)
            found = assist_service.list_sessions(
                session, project_id, caller=policy.caller_for_read(), cfg=Config.load(),
                target=TargetRef(target_kind, target_ref or "") if target_kind else None,
                status=status, author=author, limit=limit,
            )  # fmt: skip
            return {"sessions": [serialize.session_to_dict(s) for s in found]}

    @mcp.tool(name="assist_policy_get")
    def assist_policy_get(project: str) -> PolicyPayload:
        """Assistant access level of a project (own and effective) and token limits."""
        from cod_doc.config import Config
        from cod_doc.infra.db import transactional
        from cod_doc.services import request_identity
        from cod_doc.services.assist_service import policy, serialize

        sf, _ = session_factory(project)
        cfg = Config.load()
        with transactional(sf, commit=False) as session:
            project_id = require_project_id(session, project)
            row = policy.policy_get(session, project_id, cfg=cfg)
            weak = request_identity.current_role() in (
                request_identity.ROLE_READER,
                request_identity.ROLE_RESPONDER,
            )
            limits = serialize.limits_to_dict(policy.effective_limits(row, cfg, weak_role=weak))
            return {**serialize.policy_to_dict(row), "limits": limits}


def _register_turn(mcp: FastMCP) -> None:
    """Ход и управление сессией (ASI-031): расходуют LLM или пишут; не на профиле ``agent``."""

    @mcp.tool(name="assist_open")
    @_enveloped
    def assist_open(
        project: str, target_kind: AssistTargetKind, author: str, target_ref: str = ""
    ) -> SessionOpenedPayload:
        """Open the assistant session of a subject, or return the already open one.

        ``author`` (``human:…`` / ``agent:…``) is required: sessions and their LLM spend are
        booked to it, and under a token it must belong to the token owner.
        """
        from cod_doc.config import Config
        from cod_doc.infra.db import transactional
        from cod_doc.services import assist_service
        from cod_doc.services.assist_service import TargetRef, policy

        sf, _ = session_factory(project)
        cfg, ref = Config.load(), TargetRef(target_kind, target_ref)
        caller = policy.caller_from_request(author)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            existing = assist_service.list_sessions(
                session, project_id, caller=caller, cfg=cfg, target=ref, status="open", limit=1
            )
            row = assist_service.open(session, project_id, target=ref, caller=caller, cfg=cfg)
            return {"session_id": row.session_id, "created": not existing}

    @mcp.tool(name="assist_turn")
    @_enveloped
    async def assist_turn(
        project: str,
        text: str,
        author: str,
        mode: AssistMode = AssistMode.DISCUSS,
        session_id: str | None = None,
        target_kind: Annotated[AssistTargetKind | None, EMPTY_IS_NONE] = None,
        target_ref: str | None = None,
        reply_to: int | None = None,
        option: int | None = None,
        selection: str | None = None,
        anchor: str | None = None,
        wait: bool = True,
    ) -> TicketPayload | TurnResultPayload:
        """One assistant turn (spends LLM tokens booked to ``author``).

        ``mode``: discuss | generate | check. Continue a session with ``session_id`` or start
        on a subject with ``target_kind`` (question | adr | task | plan | story | finding |
        document | section | revision | project | curator_item) + ``target_ref``. Answer a
        clarifying question with ``reply_to`` (message seq) + ``option`` (1-based).
        ``wait=True`` returns the result; ``wait=False`` returns a ticket at once and runs the
        turn in the daemon (read it with ``assist_get``; a turn left running by a stopped
        daemon is closed as interrupted after the heartbeat timeout). The web panel is not
        notified of MCP turns: it refreshes by polling.
        """
        from cod_doc.config import Config
        from cod_doc.infra.db import transactional
        from cod_doc.services import assist_service, llm_gateway
        from cod_doc.services.assist_service import TargetRef, policy, serialize

        sf, _ = session_factory(project)
        cfg = Config.load()
        caller = policy.caller_from_request(author)
        with transactional(sf, commit=False) as session:
            project_id = require_project_id(session, project)
        result = await assist_service.turn(
            sf,
            project_id,
            text=text,
            mode=AssistMode(mode),
            caller=caller,
            session_id=session_id,
            target=TargetRef(target_kind, target_ref or "", selection=selection, anchor=anchor)
            if target_kind
            else None,
            reply_to=reply_to,
            option=option,
            adapter=llm_gateway.adapter_from_config(cfg),
            cfg=cfg,
            wait=wait,
        )
        if isinstance(result, assist_service.TurnTicket):
            return {**serialize.ticket_to_dict(result), "turn_id": result.turn_id}
        return serialize.turn_result_to_dict(result)

    @mcp.tool(name="assist_turn_cancel")
    @_enveloped
    def assist_turn_cancel(
        project: str, session_id: str, turn_no: int | None = None, author: str = "mcp"
    ) -> TurnCancelPayload:
        """Request cancellation of a turn (default: the session's active turn).

        A running LLM call is not interrupted: the turn stops once it returns.
        ``cancelled=false`` — no such active turn or it is already finished.
        """
        from cod_doc.config import Config
        from cod_doc.infra.db import transactional
        from cod_doc.services import assist_service
        from cod_doc.services.assist_service import policy

        sf, _ = session_factory(project)
        cfg, caller = Config.load(), policy.caller_from_request(author)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            if turn_no is None:
                active = assist_service.get(
                    session, project_id, session_id, caller=caller, cfg=cfg
                ).active_turn
                if active is None:
                    return {"session_id": session_id, "turn_no": None, "cancelled": False}
                turn_no = active.turn_no
            done = assist_service.cancel(
                session, project_id, session_id, turn_no, caller=caller, cfg=cfg
            )
            return {"session_id": session_id, "turn_no": turn_no, "cancelled": done}

    @mcp.tool(name="assist_context_set")
    @_enveloped
    def assist_context_set(
        project: str,
        session_id: str,
        add: list[str] | None = None,
        remove: list[str] | None = None,
        author: str = "mcp",
    ) -> ContextSetPayload:
        """Attach (``add``) or drop (``remove``) context chips ``kind:ref`` of an open session."""
        from cod_doc.config import Config
        from cod_doc.infra.db import transactional
        from cod_doc.services import assist_service
        from cod_doc.services.assist_service import policy, serialize

        sf, _ = session_factory(project)
        cfg, caller = Config.load(), policy.caller_from_request(author)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            items = assist_service.context_set(
                session, project_id, session_id, caller=caller, cfg=cfg,
                add=add or (), remove=remove or (),
            )  # fmt: skip
            return {
                "session_id": session_id,
                "context": [serialize.context_item_to_dict(i) for i in items],
            }

    @mcp.tool(name="assist_close")
    @_enveloped
    async def assist_close(
        project: str, session_id: str, author: str, summarize: bool = True
    ) -> SessionPayload:
        """Close a session. ``summarize=True`` asks the model for the summary (spends tokens
        booked to ``author``); without it, or when the LLM is unavailable, a deterministic
        summary is stored.
        """
        import asyncio

        from cod_doc.config import Config
        from cod_doc.infra.db import transactional
        from cod_doc.services import assist_service, llm_gateway
        from cod_doc.services.assist_service import policy, serialize

        sf, _ = session_factory(project)
        cfg, caller = Config.load(), policy.caller_from_request(author)
        with transactional(sf, commit=False) as session:
            project_id = require_project_id(session, project)
        summary = None
        if summarize and llm_gateway.is_available(cfg):
            summary = await assist_service.summarize(
                sf, project_id, session_id, caller=caller,
                adapter=llm_gateway.adapter_from_config(cfg), cfg=cfg,
            )  # fmt: skip

        def close() -> SessionPayload:
            with transactional(sf) as session:
                row = assist_service.close(
                    session, project_id, session_id, caller=caller, cfg=cfg, summary=summary
                )
                return serialize.session_to_dict(row)

        return await asyncio.to_thread(close)

    @mcp.tool(name="assist_policy_set")
    @_enveloped
    def assist_policy_set(
        project: str,
        access_level: Annotated[AssistAccessLevel | None, EMPTY_IS_NONE] = None,
        tokens_per_turn: int | str | None = None,
        tokens_per_day: int | str | None = None,
        tokens_per_member_day: int | str | None = None,
        author: str = "mcp",
    ) -> PolicyPayload:
        """Set the assistant level (off | read | draft) and token limits (admin only).

        A limit omitted stays as is; ``"default"`` resets it to the node value.
        """
        from cod_doc.config import Config
        from cod_doc.infra.db import transactional
        from cod_doc.services import assist_service
        from cod_doc.services.assist_service import policy, serialize

        def limit(value: int | str | None) -> int | policy.Unset | None:
            if value is None:
                return policy.UNSET
            return None if value == "default" else int(value)

        sf, _ = session_factory(project)
        cfg, caller = Config.load(), policy.caller_from_request(author)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            row = assist_service.policy_set(
                session, project_id, caller=caller, cfg=cfg,
                access_level=AssistAccessLevel(access_level) if access_level else None,
                tokens_per_turn=limit(tokens_per_turn),
                tokens_per_day=limit(tokens_per_day),
                tokens_per_member_day=limit(tokens_per_member_day),
            )  # fmt: skip
            limits = serialize.limits_to_dict(policy.effective_limits(row, cfg, weak_role=False))
            return {**serialize.policy_to_dict(row), "limits": limits}
