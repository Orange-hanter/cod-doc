"""DocComment service — section-anchored and document-level review notes.

Comments are user-authored meta on a document: short notes pinned to a
section (Google-Docs-style side bubbles) or to the whole doc. They are
not versioned (no Revision rows) — they exist in their own lane, survive
section edits, and are removed via explicit user action (resolve/delete)
or by applying an assistant ``section_patch`` that addresses them.

Public API:
- `create` — add a new comment (section or doc-level).
- `list_for_document` — read all comments for a doc, ordered by created.
- `update_status` — flip status to 'open' | 'resolved' | 'applied'.
- `delete` — hard-remove a comment.

Переработка секций по комментариям — ход ассистента (ASI-063): предложения
``section_patch`` с ``comment_ids``, применение переводит их в ``applied``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.domain.entities import CommentStatus
from cod_doc.infra.models import DocCommentModel, DocumentModel, SectionModel
from cod_doc.services import activity_service

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


VALID_STATUS = frozenset(status.value for status in CommentStatus)


class CommentNotFoundError(LookupError):
    pass


@dataclass(slots=True)
class DocComment:
    row_id: int
    document_id: int
    section_id: int | None
    anchor: str | None
    quote: str | None
    body: str
    author: str
    status: CommentStatus
    created: datetime
    last_updated: datetime


def _to_domain(m: DocCommentModel) -> DocComment:
    return DocComment(
        row_id=m.row_id,
        document_id=m.document_id,
        section_id=m.section_id,
        anchor=m.anchor,
        quote=m.quote,
        body=m.body,
        author=m.author,
        status=m.status,
        created=m.created,
        last_updated=m.last_updated,
    )


def _doc_in_project(
    session: Session, document_id: int, project_id: ProjectId
) -> DocumentModel | None:
    """Документ комментария, если он принадлежит проекту; иначе None (AFT-024).

    ``document_id`` и ``comment_id`` — row_id на всю hub-БД: без сверки
    проекта комментарии соседа читались, меняли статус и удалялись перебором id.
    """
    doc = session.get(DocumentModel, document_id)
    return doc if doc is not None and doc.project_id == project_id else None


def create(
    session: Session,
    *,
    project_id: ProjectId,
    document_id: int,
    body: str,
    author: str = "human:web",
    section_id: int | None = None,
    anchor: str | None = None,
    quote: str | None = None,
) -> DocComment:
    """Persist a new comment. ``section_id`` None → document-level comment.

    If ``section_id`` is given but ``anchor`` isn't, the anchor is looked
    up so the bubble can be rendered without an extra join later. Секция
    сверяется с документом всегда, а не только при пустом ``anchor``: иначе
    комментарий сохранялся с секцией чужого документа, и переработка по
    комментариям отправляла бы её тело в LLM (AFT-024).
    """
    if not body.strip():
        raise ValueError("Comment body is empty.")

    doc = _doc_in_project(session, document_id, project_id)
    if doc is None:
        raise ValueError(f"Document #{document_id} not found")

    if section_id is not None:
        sec = session.get(SectionModel, section_id)
        if sec is None:
            raise ValueError(f"Unknown section #{section_id}")
        if sec.document_id != document_id:
            raise ValueError(f"Section #{section_id} does not belong to document #{document_id}")
        if anchor is None:
            anchor = sec.anchor

    now = datetime.now(UTC)
    model = DocCommentModel(
        document_id=document_id,
        section_id=section_id,
        anchor=anchor,
        quote=(quote or None),
        body=body.strip(),
        author=author,
        status=CommentStatus.OPEN,
        created=now,
        last_updated=now,
    )
    session.add(model)
    session.flush()
    activity_service.emit_for_write(
        session,
        doc.project_id,
        "comment.created",
        author,
        scope_kind="comment",
        scope_id=str(model.row_id),
        payload={
            "document_id": document_id,
            "section_id": section_id,
            "anchor": anchor,
        },
        summary=f"Comment #{model.row_id} created on document {document_id}",
    )
    return _to_domain(model)


def list_for_document(
    session: Session,
    document_id: int,
    *,
    project_id: ProjectId,
    include_resolved: bool = True,
) -> list[DocComment]:
    """Return all comments for the doc, newest last (creation order).

    У документа чужого проекта — пусто (AFT-024).
    """
    if _doc_in_project(session, document_id, project_id) is None:
        return []
    stmt = select(DocCommentModel).where(DocCommentModel.document_id == document_id)
    if not include_resolved:
        stmt = stmt.where(DocCommentModel.status == "open")
    stmt = stmt.order_by(DocCommentModel.created)
    return [_to_domain(m) for m in session.execute(stmt).scalars()]


def _comment_in_project(
    session: Session, comment_id: int, project_id: ProjectId
) -> DocCommentModel | None:
    m = session.get(DocCommentModel, comment_id)
    if m is None or _doc_in_project(session, m.document_id, project_id) is None:
        return None
    return m


def get(session: Session, comment_id: int, *, project_id: ProjectId) -> DocComment | None:
    """Комментарий по row_id; комментарий чужого проекта — None (AFT-024)."""
    m = _comment_in_project(session, comment_id, project_id)
    return _to_domain(m) if m else None


def update_status(
    session: Session,
    *,
    project_id: ProjectId,
    comment_id: int,
    new_status: str,
    author: str = "system",
) -> DocComment:
    """Сменить статус комментария; чужой проект — ``CommentNotFoundError`` (AFT-024).

    ``author`` — автор события (ASI-063: применивший правку ``section_patch``).
    """
    if new_status not in VALID_STATUS:
        raise ValueError(f"Unknown status: {new_status}")
    m = _comment_in_project(session, comment_id, project_id)
    if m is None:
        raise CommentNotFoundError(f"comment #{comment_id}")
    m.status = CommentStatus(new_status)
    m.last_updated = datetime.now(UTC)
    session.flush()

    # Проект уже сверен в _comment_in_project — выводить его из документа заново не нужно.
    activity_service.emit_for_write(
        session,
        project_id,
        "comment.status_changed",
        author,
        scope_kind="comment",
        scope_id=str(comment_id),
        payload={"document_id": m.document_id, "new_status": new_status},
        summary=f"Comment #{comment_id} status → {new_status}",
    )
    return _to_domain(m)


def delete(session: Session, comment_id: int, *, project_id: ProjectId) -> bool:
    """Удалить комментарий; комментарий чужого проекта — False, как несуществующий."""
    m = _comment_in_project(session, comment_id, project_id)
    if m is None:
        return False
    document_id = m.document_id
    session.delete(m)
    session.flush()
    activity_service.emit_for_write(
        session,
        project_id,
        "comment.deleted",
        "system",
        scope_kind="comment",
        scope_id=str(comment_id),
        payload={"document_id": document_id},
        summary=f"Comment #{comment_id} deleted",
    )
    return True
