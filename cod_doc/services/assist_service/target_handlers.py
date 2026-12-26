"""Сессии следуют за предметом: перенос при переименовании, удаление при удалении (RFC 37 §11.2, §18).

Подписчики шины ``doc_events`` (``DocumentRenamed``, ``SectionAnchorChanged``) и
``entity_events`` (``EntityDeleted``); исполняются синхронно в сессии и транзакции издателя.
События ``activity_event`` не пишутся: след уже оставил сервис-владелец. Обработчики
возвращают ``None``, поэтому ответы ``doc_service`` (``Rewrites``) их не замечают.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from sqlalchemy import select

from cod_doc.config import Config
from cod_doc.domain.entities import AssistSessionStatus, AssistTargetKind
from cod_doc.infra.models import AssistSessionModel, DocumentModel
from cod_doc.services import doc_events, entity_events, search_service

from . import store
from .sessions import _close

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.orm import Session

    from cod_doc.domain.entities import ContextChip
    from cod_doc.domain.ids import ProjectId

__all__ = ["on_document_renamed", "on_entity_deleted", "on_section_anchor_changed", "register"]

#: ``RefKind`` → ``target_kind``; прочие виды (criterion, scenario, plan_section, module) — без действия.
_DELETABLE: Final = frozenset(
    k.value
    for k in (
        AssistTargetKind.QUESTION,
        AssistTargetKind.ADR,
        AssistTargetKind.TASK,
        AssistTargetKind.PLAN,
        AssistTargetKind.STORY,
        AssistTargetKind.FINDING,
        AssistTargetKind.DOCUMENT,
        AssistTargetKind.SECTION,
    )
)


def _move(session: Session, row: AssistSessionModel, new_ref: str, now: datetime) -> None:
    """Сменить адрес; открытая сессия, у которой на новом адресе уже есть открытая, закрывается."""
    if row.status == AssistSessionStatus.OPEN.value:
        other = store.open_session_for(session, row.project_id, row.target_kind, new_ref)
        if other is not None and other.row_id != row.row_id:
            _close(session, row, summary=None, closed_by="system", now=now, cfg=Config.load())
    row.target_ref = new_ref
    session.flush()  # индекс уникальности проверяется сразу, а не на коммите издателя


def _rewrite_chips(session: Session, project_id: ProjectId, rename: Callable[[str], str]) -> None:
    """Переписать ``ref`` чипов; список присваивается целиком (JSON на месте не отслеживается)."""
    for row in session.scalars(
        select(AssistSessionModel).where(AssistSessionModel.project_id == project_id)
    ):
        chips: list[ContextChip] = [
            {**c, "ref": rename(ref)} for c in row.context_json if (ref := c.get("ref"))
        ]
        if chips and chips != list(row.context_json):
            row.context_json = chips


def _sessions(session: Session, project_id: ProjectId, kind: str) -> list[AssistSessionModel]:
    return list(
        session.scalars(
            select(AssistSessionModel).where(
                AssistSessionModel.project_id == project_id,
                AssistSessionModel.target_kind == kind,
            )
        )
    )


def on_document_renamed(event: doc_events.DocumentRenamed) -> None:
    old, new = event.old_doc_key, event.new_doc_key
    if old == new:
        return
    session, now = event.session, datetime.now(UTC)
    for row in _sessions(session, event.project_id, AssistTargetKind.DOCUMENT.value):
        if row.target_ref == old:
            _move(session, row, new, now)
    for row in _sessions(session, event.project_id, AssistTargetKind.SECTION.value):
        if row.target_ref.startswith(old + "#"):
            _move(session, row, new + row.target_ref[len(old) :], now)

    def rename(ref: str) -> str:
        kind, _, key = ref.partition(":")
        if kind == "document" and key == old:
            return f"document:{new}"
        if kind == "section" and key.startswith(old + "#"):
            return f"section:{new}{key[len(old) :]}"
        return ref

    _rewrite_chips(session, event.project_id, rename)


def on_section_anchor_changed(event: doc_events.SectionAnchorChanged) -> None:
    if event.old_anchor == event.new_anchor:
        return
    session = event.session
    doc = session.get(DocumentModel, event.document_id)
    if doc is None:
        return
    old, new = f"{doc.doc_key}#{event.old_anchor}", f"{doc.doc_key}#{event.new_anchor}"
    now = datetime.now(UTC)
    for row in _sessions(session, event.project_id, AssistTargetKind.SECTION.value):
        if row.target_ref == old:
            _move(session, row, new, now)
    _rewrite_chips(
        session, event.project_id, lambda ref: f"section:{new}" if ref == f"section:{old}" else ref
    )


def on_entity_deleted(event: entity_events.EntityDeleted) -> None:
    kind = event.kind.value
    if kind not in _DELETABLE:
        return
    session = event.session
    for row in _sessions(session, event.project_id, kind):
        by_uid = event.uid is not None and row.target_uid == event.uid
        by_key = event.key is not None and row.target_ref == event.key
        if by_uid or by_key:
            _drop(session, row)
    if kind == AssistTargetKind.DOCUMENT.value and event.key is not None:
        for row in _sessions(session, event.project_id, AssistTargetKind.SECTION.value):
            if row.target_ref.startswith(event.key + "#"):
                _drop(session, row)


def _drop(session: Session, row: AssistSessionModel) -> None:
    # Активный ход уходит каскадом: исполнитель найдёт ход исчезнувшим и остановится без записи.
    search_service.unindex_assist_session(
        session, project_id=row.project_id, session_id=row.session_id
    )
    store.delete_session(session, row)


def register() -> None:
    doc_events.subscribe(doc_events.DocumentRenamed, on_document_renamed)
    doc_events.subscribe(doc_events.SectionAnchorChanged, on_section_anchor_changed)
    entity_events.subscribe(entity_events.EntityDeleted, on_entity_deleted)
