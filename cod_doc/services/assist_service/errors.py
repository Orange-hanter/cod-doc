"""Ошибки ассистента (RFC 37 §13.3). Лист: только stdlib.

``code`` отдают поверхности MCP/CLI в конверте ошибки.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, ClassVar, Literal

if TYPE_CHECKING:
    from datetime import datetime


class AssistError(Exception):
    code: ClassVar[str] = "assist_error"


class AssistDisabledError(AssistError):
    """``access_level = off``."""

    code: ClassVar[str] = "assist_disabled"


class AssistAccessError(AssistError):
    """Роль или уровень не позволяют действие; ``required`` — что нужно."""

    code: ClassVar[str] = "assist_access"

    def __init__(self, required: str) -> None:
        super().__init__(f"требуется: {required}")
        self.required = required


class AssistBusyError(AssistError):
    """В сессии уже идёт ход."""

    code: ClassVar[str] = "assist_busy"

    def __init__(self, turn_no: int, requested_by: str) -> None:
        super().__init__(f"в сессии идёт ход №{turn_no} ({requested_by})")
        self.turn_no = turn_no
        self.requested_by = requested_by


class AssistBudgetError(AssistError):
    code: ClassVar[str] = "assist_budget"

    def __init__(
        self, scope: Literal["turn", "member", "project"], resets_at: datetime | None = None
    ) -> None:
        super().__init__(f"исчерпан лимит токенов: {scope}")
        self.scope = scope
        self.resets_at = resets_at


class AssistTargetError(AssistError):
    """Предмет не найден или для него нет линзы."""

    code: ClassVar[str] = "assist_target"

    def __init__(self, kind: str, ref: str, hint: str = "") -> None:
        super().__init__(f"предмет не найден: {kind}:{ref}" + (f" ({hint})" if hint else ""))
        self.kind = kind
        self.ref = ref


class AssistPrivacyError(AssistError):
    """Предмет закрыт от LLM."""

    code: ClassVar[str] = "assist_privacy"

    def __init__(self, ref: str, reason: Literal["llm-ignore", "restricted"]) -> None:
        super().__init__(f"{ref} закрыт от LLM: {reason}")
        self.ref = ref
        self.reason = reason


class AssistSessionClosedError(AssistError):
    code: ClassVar[str] = "assist_session_closed"

    def __init__(self, session_id: str) -> None:
        super().__init__(f"сессия {session_id} закрыта")
        self.session_id = session_id


class AssistProtocolError(AssistError):
    """Внутренняя; наружу уходит как ``stopped="error"``."""

    code: ClassVar[str] = "assist_protocol"

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class AssistLLMUnavailableError(AssistError):
    """LLM не настроен."""

    code: ClassVar[str] = "assist_llm_unavailable"
