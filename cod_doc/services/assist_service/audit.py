"""Единственная точка эмита ``assist.*`` (RFC 37 §15.5, §22.1).

Под Bearer-токеном ``activity_service.emit`` сверяет ``author`` с владельцем
токена всегда, а ``agent:assist`` не принадлежит ни одному токену. Запись
делает сервер, поэтому ``emit`` идёт под :func:`request_identity.suspended`.
Блок узкий: свои ``local``-таблицы (``assist_*``) пишутся без него —
``check_write`` срабатывает только внутри ``activity_service.emit``.
Применение предложений под этим блоком не выполняется никогда.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from cod_doc.domain.entities import ASSIST_AUTHOR, AssistTargetKind
from cod_doc.services import activity_service, request_identity

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from sqlalchemy.orm import Session

__all__ = ["EventScope", "as_assistant", "emit", "scope_for"]

_KIND_PREFIX: Final = "assist."
#: Предметы, чья область события — их собственное имя (``sync_registry._PLAIN_EVENT_SCOPES``).
_OWN_SCOPE: Final = frozenset({"question", "adr", "task", "plan", "story", "finding"})
_PROJECT_SCOPE: Final = frozenset({"project", "curator_item", "revision"})


@dataclass(frozen=True, slots=True)
class EventScope:
    kind: str  # из sync_registry: иначе событие останется local и не поедет
    id: str


def scope_for(target_kind: str, target_ref: str, *, project_scope_id: str) -> EventScope:
    """Область события по предмету сессии; ``project_scope_id`` — слаг, как у ``repair_service``."""
    kind = AssistTargetKind(target_kind).value
    if kind in _OWN_SCOPE:
        return EventScope(kind, target_ref)
    if kind == AssistTargetKind.DOCUMENT.value:
        return EventScope("doc", target_ref)
    if kind == AssistTargetKind.SECTION.value:
        return EventScope("section", target_ref)
    return EventScope("project", project_scope_id)


def as_assistant() -> AbstractContextManager[None]:
    """Блок без привязки токена — второй и последний вход (запрос approval от ``agent:assist``).

    Внутри допустимо: ``approval_service.request_doc_patch(requested_by="agent:assist")``.
    Запрещено: любой вызов сервисов-владельцев (``doc_service``, ``task_service``, …) —
    они проверяют право вызывающего, а здесь его нет.
    """
    return request_identity.suspended()


def emit(
    session: Session,
    project_id: int,
    kind: str,
    *,
    scope: EventScope,
    payload: dict[str, Any],
    summary: str | None = None,
) -> None:
    """Записать событие ассистента от ``agent:assist``; ``kind`` обязан начинаться с ``assist.``."""
    if not kind.startswith(_KIND_PREFIX):
        raise ValueError(f"audit.emit пишет только {_KIND_PREFIX}*, получено {kind!r}")
    with as_assistant():
        activity_service.emit_for_write(
            session,
            project_id,
            kind,
            ASSIST_AUTHOR,
            scope_kind=scope.kind,
            scope_id=scope.id,
            payload=payload,
            summary=summary,
        )
