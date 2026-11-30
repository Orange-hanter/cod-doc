"""MCP ``assist_*``: ассистент страницы (RFC 37 §17, ASI-030).

Чтение без расхода LLM: карточка пробелов, сессия, список сессий, политика.
Ошибки ассистента (``AssistError``) отдаются конвертом ``{ok: false, error: {...}}``;
ошибки доступа слоя токенов (``AccessDeniedError``, SYNC-202) — исключением, как у
остальных тулов.
"""

from __future__ import annotations

import functools
import inspect
from typing import TYPE_CHECKING, Any

from cod_doc.mcp.tools._db import require_project_id, session_factory
from cod_doc.mcp.tools.context_tools import _envelope_error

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


def _enveloped(fn: Callable[..., Any]) -> Callable[..., Any]:
    """``AssistError``/ошибка шлюза → конверт ошибки вместо исключения."""
    from cod_doc.services.assist_service import AssistError
    from cod_doc.services.llm_gateway import LLMUnavailableError

    def fail(exc: Exception) -> dict[str, Any]:
        code = getattr(exc, "code", "assist_llm_unavailable")
        hint, related = _HINTS.get(code, (None, []))
        return _envelope_error(
            code, str(exc), hint=hint, related_tools=related, retry_safe=code in _RETRY_SAFE
        )

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def awrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
            try:
                result: dict[str, Any] = await fn(*args, **kwargs)
            except (AssistError, LLMUnavailableError) as exc:
                return fail(exc)
            return result

        return awrapper

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            result: dict[str, Any] = fn(*args, **kwargs)
        except (AssistError, LLMUnavailableError) as exc:
            return fail(exc)
        return result

    return wrapper


def register(mcp: FastMCP) -> None:
    @mcp.tool(name="assist_gaps")
    @_enveloped
    def assist_gaps(project: str, target_kind: str, target_ref: str = "") -> dict[str, Any]:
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
    ) -> dict[str, Any]:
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
        target_kind: str | None = None,
        target_ref: str | None = None,
        status: str | None = None,
        author: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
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
    def assist_policy_get(project: str) -> dict[str, Any]:
        """Assistant access level of a project (own and effective) and token limits."""
        from dataclasses import asdict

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
            limits = asdict(policy.effective_limits(row, cfg, weak_role=weak))
            return serialize.policy_to_dict(row) | {"limits": limits}
