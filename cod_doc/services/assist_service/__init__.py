"""Ассистент страницы (RFC 37). Публичные функции добавляют ASI-013…; здесь — типы и ошибки."""

from __future__ import annotations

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
]
