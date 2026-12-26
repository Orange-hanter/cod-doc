"""Единственная точка эмита ``assist.*`` (RFC 37 §15.5, §22.1).

Под Bearer-токеном ``activity_service.emit`` сверяет ``author`` с владельцем
токена всегда, а ``agent:assist`` не принадлежит ни одному токену. Запись
делает сервер, поэтому ``emit`` идёт под :func:`request_identity.suspended`.
Блок узкий: свои ``local``-таблицы (``assist_*``) пишутся без него —
``check_write`` срабатывает только внутри ``activity_service.emit``.
Применение предложений под этим блоком не выполняется никогда.
"""

from __future__ import annotations

import socket
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from cod_doc.domain.entities import ASSIST_AUTHOR, AssistTargetKind
from cod_doc.services import activity_service, request_identity

if TYPE_CHECKING:
    from collections.abc import Sequence
    from contextlib import AbstractContextManager

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonObject
    from cod_doc.infra.models import AssistSessionModel, AssistTurnModel

__all__ = [
    "EventScope",
    "as_assistant",
    "emit",
    "emit_closed",
    "emit_opened",
    "emit_turn",
    "scope_for",
]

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
    project_id: ProjectId,
    kind: str,
    *,
    scope: EventScope,
    payload: JsonObject,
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
    session.flush()  # сессии без autoflush: событие видно сразу


def emit_turn(
    session: Session,
    row: AssistSessionModel,
    turn: AssistTurnModel,
    *,
    project_slug: str,
    read: Sequence[JsonObject] = (),
    proposals: Sequence[str] = (),
    remarks: int = 0,
    unconfirmed: int = 0,
    masked: int = 0,
    masked_guard: int = 0,
    refused: int = 0,
) -> None:
    """Событие ``assist.turn`` завершённого хода — одно на ход, в том числе прерванный."""
    emit(
        session,
        row.project_id,
        "assist.turn",
        scope=scope_for(row.target_kind, row.target_ref, project_scope_id=project_slug),
        payload={
            "session_id": row.session_id,
            "turn_no": turn.turn_no,
            "mode": turn.mode,
            "invoked_by": turn.requested_by,
            "role": turn.requester_role,
            "target": f"{row.target_kind}:{row.target_ref}",
            "read": list(read),
            "returned": {
                "stopped": turn.stopped,
                "proposals": list(proposals),
                "remarks": remarks,
                "unconfirmed": unconfirmed,
            },
            "tokens_in": turn.tokens_in,
            "tokens_out": turn.tokens_out,
            "masked": masked,
            "masked_guard": masked_guard,
            "refused": refused,
            "node": socket.gethostname(),
        },
        summary=f"ход {turn.mode}: {turn.stopped}",
    )


def emit_opened(
    session: Session, row: AssistSessionModel, *, invoked_by: str, role: str, project_slug: str
) -> None:
    emit(
        session,
        row.project_id,
        "assist.opened",
        scope=scope_for(row.target_kind, row.target_ref, project_scope_id=project_slug),
        payload={
            "session_id": row.session_id,
            "lens": row.lens,
            "target": f"{row.target_kind}:{row.target_ref}",
            "invoked_by": invoked_by,
            "role": role,
        },
    )


def emit_closed(
    session: Session,
    row: AssistSessionModel,
    *,
    closed_by: str,
    applied: int,
    denied: int,
    project_slug: str,
) -> None:
    emit(
        session,
        row.project_id,
        "assist.closed",
        scope=scope_for(row.target_kind, row.target_ref, project_scope_id=project_slug),
        payload={
            "session_id": row.session_id,
            "closed_by": closed_by,
            "applied": applied,
            "denied": denied,
        },
    )
