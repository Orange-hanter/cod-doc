"""Ассистент страницы (RFC 37). Публичные функции добавляют ASI-013…; здесь — типы и ошибки."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cod_doc.domain.entities import (
    ASSIST_AUTHOR,
    AssistAccessLevel,
    AssistMessage,
    AssistMessageKind,
    AssistMessageRole,
    AssistMode,
    AssistPolicy,
    AssistSession,
    AssistSessionStatus,
    AssistStopped,
    AssistTargetKind,
    AssistTurn,
    AssistTurnStatus,
)

from . import sessions
from .errors import (
    AssistAccessError,
    AssistBudgetError,
    AssistBusyError,
    AssistDisabledError,
    AssistError,
    AssistLLMUnavailableError,
    AssistPrivacyError,
    AssistProtocolError,
    AssistSessionClosedError,
    AssistTargetError,
)
from .lenses import GapCard, TargetRef, resolve_target
from .policy import policy_set
from .sessions import (
    SessionView,
    close,
    context_set,
    get,
    list_sessions,
    own_project_session_id,
    summarize,
)
from .sessions import open as open
from .turns import (
    TurnResult,
    TurnTicket,
    abort,
    cancel,
    recover_interrupted,
    recover_registered,
    turn,
    turn_run,
    turn_start,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def gaps(session: Session, project_id: ProjectId, target: TargetRef) -> GapCard:
    """Карточка пробелов предмета: правила без LLM и записей (RFC 37 §3.4, §13.3).

    Доступ проверяет поверхность, знающая вызывающего (``policy.authorize(action="gaps")``).
    """
    lens, info = resolve_target(session, project_id, target)
    gaps = tuple(lens.gaps(session, project_id, info))
    return GapCard(target=TargetRef(info.kind, info.ref), lens=lens.name, gaps=gaps)


__all__ = [
    "ASSIST_AUTHOR",
    "AssistAccessError",
    "AssistAccessLevel",
    "AssistBudgetError",
    "AssistBusyError",
    "AssistDisabledError",
    "AssistError",
    "AssistLLMUnavailableError",
    "AssistMessage",
    "AssistMessageKind",
    "AssistMessageRole",
    "AssistMode",
    "AssistPolicy",
    "AssistPrivacyError",
    "AssistProtocolError",
    "AssistSession",
    "AssistSessionClosedError",
    "AssistSessionStatus",
    "AssistStopped",
    "AssistTargetError",
    "AssistTargetKind",
    "AssistTurn",
    "AssistTurnStatus",
    "GapCard",
    "SessionView",
    "TargetRef",
    "TurnResult",
    "TurnTicket",
    "abort",
    "cancel",
    "close",
    "context_set",
    "gaps",
    "get",
    "list_sessions",
    "open",
    "own_project_session_id",
    "policy_set",
    "recover_interrupted",
    "recover_registered",
    "sessions",
    "summarize",
    "turn",
    "turn_run",
    "turn_start",
]
