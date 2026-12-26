"""Question CRUD and lifecycle — create, read, update, resolve, drop, reopen.

Every mutation writes a revision and emits an activity event in one atomic
call (ADO-040) and refreshes the question's FTS row. Options and links are
revisioned under their parent ``EntityKind.QUESTION``, as scenario steps are
under their scenario.

None of this touches ``document`` / ``section``: a question is never
projected into markdown.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from cod_doc.domain.entities import (
    OpenQuestion,
    Priority,
    QuestionLinkKind,
    QuestionRelation,
    QuestionStatus,
)
from cod_doc.domain.relations import ENTITY_KINDS, EntityRef, RefKind
from cod_doc.infra.models import OpenQuestionModel, QuestionLinkModel, QuestionOptionModel
from cod_doc.infra.repositories import OpenQuestionRepository
from cod_doc.services import (
    activity_service,
    entity_events,
    relation_service,
    request_identity,
    search_service,
)
from cod_doc.services.sync_service import leases

from ._internals import (
    _next_question_id,
    _require_question,
    audit_kwargs,
    validate_question_id,
    validate_ref,
    validate_text,
)
from ._types import QuestionAlreadyExistsError, QuestionOptionNotFoundError, QuestionStateError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

# Порядок выдачи: сначала открытые, внутри — по срочности.
_STATUS_ORDER = {s: i for i, s in enumerate(QuestionStatus)}
_PRIORITY_ORDER = {p: i for i, p in enumerate(Priority)}


def _record(
    session: Session,
    model: OpenQuestionModel,
    *,
    author: str,
    op: str,
    reason: str | None,
    summary: str,
    payload: dict[str, object],
    preauthorized: bool = False,
) -> None:
    """Revision + activity event + FTS refresh — один вызов на мутацию (ADO-040)."""
    session.flush()
    activity_service.write_revision_and_emit_event(
        session,
        **audit_kwargs(
            model, author=author, op=op, reason=reason, summary=summary, payload=payload
        ),
        preauthorized=preauthorized,
    )
    search_service.index_question(session, model)
    session.flush()


def create(
    session: Session,
    *,
    project_id: ProjectId,
    title: str,
    question: str,
    author: str,
    context: str | None = None,
    priority: Priority = Priority.MEDIUM,
    owner: str | None = None,
    options: Sequence[tuple[str, str | None]] = (),
    question_id: str | None = None,
    source_doc_key: str | None = None,
    reason: str | None = None,
) -> OpenQuestion:
    """Persist a question (+ optional ``(title, body)`` options) in status ``open``."""
    validate_text("title", title)
    validate_text("question", question)
    for opt_title, _ in options:
        validate_text("option title", opt_title)

    repo = OpenQuestionRepository(session)
    qid = question_id or _next_question_id(session, project_id)
    if not leases.is_provisional(qid):  # провизорный ID генератора (CLO-030)
        validate_question_id(qid)
    if repo.get_by_question_id(project_id, qid) is not None:
        raise QuestionAlreadyExistsError(qid)

    now = datetime.now(UTC)
    created = repo.add(
        OpenQuestion(
            project_id=project_id,
            question_id=qid,
            title=title,
            question=question,
            context=context,
            priority=priority,
            owner=owner,
            author=author,
            source_doc_key=source_doc_key,
            created=now,
            last_updated=now,
        )
    )
    assert created.row_id is not None
    for i, (opt_title, opt_body) in enumerate(options, start=1):
        session.add(
            QuestionOptionModel(
                question_row_id=created.row_id,
                position=i,
                title=opt_title,
                body=opt_body,
                chosen=False,
            )
        )

    model = _require_question(session, project_id, qid)
    _record(
        session,
        model,
        author=author,
        op="created",
        reason=reason,
        summary=f"Question {qid} opened: {title}",
        payload={
            "priority": priority.value,
            "owner": owner,
            "option_count": len(options),
            "source_doc_key": source_doc_key,
        },
    )
    fresh = get(session, project_id, qid)
    assert fresh is not None
    return fresh


def get(session: Session, project_id: ProjectId, question_id: str) -> OpenQuestion | None:
    """Вопрос проекта; закреплённый провизорный ``Q-~xxxx`` — по алиасу (CLO-030)."""
    repo = OpenQuestionRepository(session)
    found = repo.get_by_question_id(project_id, question_id)
    if found is None:
        current = leases.current_id(session, project_id, "open_question", question_id)
        if current is not None:
            found = repo.get_by_question_id(project_id, current)
    return found


def list_for_project(
    session: Session,
    project_id: ProjectId,
    *,
    status: QuestionStatus | None = None,
    owner: str | None = None,
    priority: Priority | None = None,
    linked_to: tuple[QuestionLinkKind, str] | None = None,
) -> list[OpenQuestion]:
    """Questions of the project; open first, then by priority and id.

    ``linked_to`` — рёбра и прежней таблицы, и графа (``relate``, REL-020), ровно к этой
    цели: у документа секции не считаются.
    """
    stmt = select(OpenQuestionModel).where(OpenQuestionModel.project_id == project_id)
    if status is not None:
        stmt = stmt.where(OpenQuestionModel.status == status)
    if owner is not None:
        stmt = stmt.where(OpenQuestionModel.owner == owner)
    if priority is not None:
        stmt = stmt.where(OpenQuestionModel.priority == priority)
    if linked_to is not None:
        kind, ref = linked_to
        legacy = select(QuestionLinkModel.question_row_id).where(
            QuestionLinkModel.to_kind == kind, QuestionLinkModel.to_ref == ref
        )
        stmt = stmt.where(
            or_(
                OpenQuestionModel.row_id.in_(legacy),
                OpenQuestionModel.question_id.in_(
                    _graph_question_ids(session, project_id, kind, ref)
                ),
            )
        )
    repo = OpenQuestionRepository(session)
    found = [repo._to_domain(m) for m in session.execute(stmt).scalars()]
    found.sort(
        key=lambda q: (
            _STATUS_ORDER[q.status],
            _PRIORITY_ORDER[q.priority],
            q.question_id,
        )
    )
    return found


def _graph_question_ids(
    session: Session, project_id: ProjectId, kind: QuestionLinkKind, ref: str
) -> set[str]:
    target = EntityRef(RefKind(kind.value), ref)
    if target.kind not in ENTITY_KINDS:  # code/url — литералы, строки в БД у них нет
        return set()
    found = relation_service.neighbours(
        session, project_id=project_id, refs=[target], kind=RefKind.QUESTION
    )
    return {question_id for question_id, _ in found}


def update(
    session: Session,
    *,
    project_id: ProjectId,
    question_id: str,
    author: str,
    title: str | None = None,
    question: str | None = None,
    context: str | None = None,
    priority: Priority | None = None,
    owner: str | None = None,
    reason: str | None = None,
) -> OpenQuestion:
    """Patch the given fields; ``owner=""`` / ``context=""`` clear the value."""
    model = _require_question(session, project_id, question_id)
    changed: dict[str, object] = {}

    if title is not None and title != model.title:
        validate_text("title", title)
        changed["title"] = model.title = title
    if question is not None and question != model.question:
        validate_text("question", question)
        changed["question"] = model.question = question
    if context is not None and (context or None) != model.context:
        changed["context"] = model.context = context or None
    if priority is not None and priority != model.priority:
        changed["priority"] = model.priority = priority
    if owner is not None and (owner or None) != model.owner:
        changed["owner"] = model.owner = owner or None

    if changed:
        model.last_updated = datetime.now(UTC)
        _record(
            session,
            model,
            author=author,
            op="updated",
            reason=reason,
            summary=f"Question {question_id} updated",
            payload={"fields": sorted(changed), **changed},
        )
    updated = get(session, project_id, question_id)
    assert updated is not None
    return updated


def _mark_chosen(model: OpenQuestionModel, position: int | None) -> None:
    if position is not None and all(o.position != position for o in model.options):
        raise QuestionOptionNotFoundError(f"{model.question_id} option #{position}")
    for opt in model.options:
        opt.chosen = opt.position == position


def resolve(
    session: Session,
    *,
    project_id: ProjectId,
    question_id: str,
    author: str,
    resolution: str | None = None,
    by_adr: str | None = None,
    chosen_option: int | None = None,
    reason: str | None = None,
) -> OpenQuestion:
    """Close an open question with an answer.

    At least one of ``resolution`` / ``by_adr`` / ``chosen_option`` is
    required — a question closed without any answer is ``drop``, not
    ``resolve``. ``by_adr`` also records a ``resolved_by`` edge to the ADR so
    the answer is reachable from the link list and ``question list
    --linked-to adr:ADR-NNN``.

    Это единственная запись, открытая слабым ролям: ``responder`` отвечает на
    любой вопрос проекта, ``reader`` — только на адресованный ему (``owner`` —
    его handle); остальных отклоняет ``request_identity.check_question_answer``.
    """
    model = _require_question(session, project_id, question_id)
    if model.status != QuestionStatus.OPEN:
        raise QuestionStateError(f"{question_id} is {model.status}; reopen it first")
    if not (resolution and resolution.strip()) and by_adr is None and chosen_option is None:
        raise QuestionStateError("resolve needs a resolution text, an ADR or a chosen option")
    if by_adr is not None:
        validate_ref(QuestionLinkKind.ADR, by_adr)
    preauthorized = request_identity.check_question_answer(author, model.owner, question_id)

    _mark_chosen(model, chosen_option)
    now = datetime.now(UTC)
    model.status = QuestionStatus.RESOLVED
    model.resolution = resolution or None
    model.resolved_by_adr = by_adr
    model.resolved_at = now
    model.last_updated = now
    if by_adr is not None and not any(
        link.to_kind == QuestionLinkKind.ADR
        and link.to_ref == by_adr
        and link.relation == QuestionRelation.RESOLVED_BY
        for link in model.links
    ):
        model.links.append(
            QuestionLinkModel(
                to_kind=QuestionLinkKind.ADR,
                to_ref=by_adr,
                relation=QuestionRelation.RESOLVED_BY,
            )
        )

    _record(
        session,
        model,
        author=author,
        op="resolved",
        reason=reason,
        summary=f"Question {question_id} resolved" + (f" by {by_adr}" if by_adr else ""),
        payload={"by_adr": by_adr, "chosen_option": chosen_option, "resolution": resolution},
        preauthorized=preauthorized,
    )
    resolved = get(session, project_id, question_id)
    assert resolved is not None
    return resolved


def drop(
    session: Session,
    *,
    project_id: ProjectId,
    question_id: str,
    author: str,
    resolution: str,
    reason: str | None = None,
) -> OpenQuestion:
    """Close a question without an answer; ``resolution`` says why it was dropped."""
    validate_text("resolution", resolution)
    model = _require_question(session, project_id, question_id)
    if model.status != QuestionStatus.OPEN:
        raise QuestionStateError(f"{question_id} is {model.status}; reopen it first")

    now = datetime.now(UTC)
    model.status = QuestionStatus.DROPPED
    model.resolution = resolution
    model.resolved_at = now
    model.last_updated = now
    _record(
        session,
        model,
        author=author,
        op="dropped",
        reason=reason,
        summary=f"Question {question_id} dropped",
        payload={"resolution": resolution},
    )
    dropped = get(session, project_id, question_id)
    assert dropped is not None
    return dropped


def reopen(
    session: Session,
    *,
    project_id: ProjectId,
    question_id: str,
    author: str,
    reason: str | None = None,
) -> OpenQuestion:
    """Return a resolved/dropped question to ``open``.

    The previous answer is cleared from the row — it stays in the revision
    history, and a reopened question with a stale answer next to it reads as
    still answered. ``resolved_by`` edges are kept: they are part of the
    discussion trail.
    """
    model = _require_question(session, project_id, question_id)
    if model.status == QuestionStatus.OPEN:
        raise QuestionStateError(f"{question_id} is already open")

    old = model.status
    model.status = QuestionStatus.OPEN
    model.resolution = None
    model.resolved_by_adr = None
    model.resolved_at = None
    model.last_updated = datetime.now(UTC)
    _mark_chosen(model, None)
    _record(
        session,
        model,
        author=author,
        op="reopened",
        reason=reason,
        summary=f"Question {question_id} reopened",
        payload={"old_status": old},
    )
    reopened = get(session, project_id, question_id)
    assert reopened is not None
    return reopened


def delete(
    session: Session,
    *,
    project_id: ProjectId,
    question_id: str,
    author: str,
    reason: str | None = None,
) -> OpenQuestion:
    """Удалить вопрос вместе с вариантами и ссылками; вернуть снимок до удаления.

    ``drop`` — закрытие без ответа, вопрос остаётся в истории проекта;
    ``delete`` — для вопроса, которого не должно было быть (дубль, мусор
    импорта, тестовая запись). Статус не важен: удалить можно и открытый, и
    закрытый.

    Каскад (та же транзакция): строки ``open_question_option`` и
    ``open_question_link`` (ORM ``delete-orphan`` + FK ``CASCADE``), строка
    FTS. Ревизии не трогаются — журнал append-only: ревизия ``deleted``
    пишется до удаления строки и несёт заголовок и текст вопроса, чтобы по
    истории было видно, что именно удалили.
    """
    model = _require_question(session, project_id, question_id)
    qid = model.question_id
    snapshot = get(session, project_id, qid)
    assert snapshot is not None
    session.flush()
    activity_service.write_revision_and_emit_event(
        session,
        **audit_kwargs(
            model,
            author=author,
            op="deleted",
            reason=reason,
            summary=f"Question {qid} deleted: {model.title}",
            payload={
                "title": model.title,
                "question": model.question,
                "status": model.status,
                "option_count": len(model.options),
                "link_count": len(model.links),
            },
        ),
    )
    search_service.delete_entity(session, kind="question", ref=qid, project_id=project_id)
    entity_events.publish_deleted(
        session, project_id, RefKind.QUESTION, model.uid, key=qid, author=author
    )
    session.delete(model)
    session.flush()
    return snapshot
