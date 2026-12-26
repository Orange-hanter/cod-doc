"""Question edges — what a question is about, blocks, or is answered by.

``to_ref`` is validated for shape on write and for existence by
:func:`cod_doc.services.question_service.verify.verify_links`: a question is
often written before the task that will answer it exists.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import or_, select

from cod_doc.domain.entities import (
    OpenQuestion,
    Priority,
    QuestionLink,
    QuestionLinkKind,
    QuestionRelation,
    QuestionStatus,
    TaskStatus,
    equivalent_task_statuses,
)
from cod_doc.domain.relations import ENTITY_KINDS, EntityRef, RefKind
from cod_doc.infra.models import (
    DocumentModel,
    OpenQuestionModel,
    QuestionLinkModel,
    SectionModel,
    TaskModel,
)
from cod_doc.infra.repositories import OpenQuestionRepository, QuestionLinkRepository
from cod_doc.services import activity_service, relation_service, search_service

from ._internals import _require_question, audit_kwargs, validate_ref

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

    from ._types import AnsweredQuestionPayload, QuestionHintPayload


def _record(
    session: Session,
    model: OpenQuestionModel,
    *,
    author: str,
    op: str,
    reason: str | None,
    summary: str,
    payload: dict[str, object],
) -> None:
    """Revision + activity event + FTS refresh — один вызов на мутацию (ADO-040)."""
    session.flush()
    activity_service.write_revision_and_emit_event(
        session,
        **audit_kwargs(
            model, author=author, op=op, reason=reason, summary=summary, payload=payload
        ),
    )
    search_service.index_question(session, model)
    session.flush()


def list_links(session: Session, question_row_id: int) -> list[QuestionLink]:
    return QuestionLinkRepository(session).list_for_question(question_row_id)


def _find_edge(
    model: OpenQuestionModel,
    to_kind: QuestionLinkKind,
    to_ref: str,
    relation: QuestionRelation,
) -> QuestionLinkModel | None:
    for edge in model.links:
        if edge.to_kind == to_kind and edge.to_ref == to_ref and edge.relation == relation:
            return edge
    return None


def link(
    session: Session,
    *,
    project_id: ProjectId,
    question_id: str,
    to_kind: QuestionLinkKind,
    to_ref: str,
    relation: QuestionRelation,
    author: str,
    note: str | None = None,
    reason: str | None = None,
) -> QuestionLink:
    """Attach an edge. Re-attaching the same edge only updates its note."""
    validate_ref(to_kind, to_ref)
    model = _require_question(session, project_id, question_id)
    repo = QuestionLinkRepository(session)

    existing = _find_edge(model, to_kind, to_ref, relation)
    if existing is not None:
        if note is not None and note != existing.note:
            existing.note = note or None
            session.flush()
        return repo._to_domain(existing)

    edge = QuestionLinkModel(to_kind=to_kind, to_ref=to_ref, relation=relation, note=note)
    model.links.append(edge)
    model.last_updated = datetime.now(UTC)
    payload: dict[str, object] = {
        "to_kind": to_kind.value,
        "to_ref": to_ref,
        "relation": relation.value,
    }
    _record(
        session,
        model,
        author=author,
        op="linked",
        reason=reason,
        summary=f"Question {question_id} {relation.value} → {to_kind.value}:{to_ref}",
        payload=payload,
    )
    return repo._to_domain(edge)


def unlink(
    session: Session,
    *,
    project_id: ProjectId,
    question_id: str,
    to_kind: QuestionLinkKind,
    to_ref: str,
    relation: QuestionRelation,
    author: str,
    reason: str | None = None,
) -> bool:
    """Detach an edge. Returns False when there was nothing to detach."""
    model = _require_question(session, project_id, question_id)
    existing = _find_edge(model, to_kind, to_ref, relation)
    if existing is None:
        return False
    model.links.remove(existing)
    model.last_updated = datetime.now(UTC)
    _record(
        session,
        model,
        author=author,
        op="unlinked",
        reason=reason,
        summary=f"Question {question_id} ⊘ {to_kind.value}:{to_ref}",
        payload={"to_kind": to_kind.value, "to_ref": to_ref, "relation": relation.value},
    )
    return True


def questions_for_targets(
    session: Session,
    project_id: ProjectId,
    targets: list[tuple[QuestionLinkKind, str]],
    *,
    status: QuestionStatus | None = QuestionStatus.OPEN,
) -> dict[tuple[str, str], list[OpenQuestion]]:
    """Questions linked to each target, keyed by ``(to_kind, to_ref)``.

    One query for the whole batch — used by task/context views that show
    «вопросы по этой задаче» next to many targets at once.
    """
    if not targets:
        return {}
    kinds = {k.value for k, _ in targets}
    refs = {r for _, r in targets}
    stmt = (
        select(QuestionLinkModel.to_kind, QuestionLinkModel.to_ref, OpenQuestionModel)
        .join(OpenQuestionModel, OpenQuestionModel.row_id == QuestionLinkModel.question_row_id)
        .where(
            OpenQuestionModel.project_id == project_id,
            QuestionLinkModel.to_kind.in_(kinds),
            QuestionLinkModel.to_ref.in_(refs),
        )
        .order_by(OpenQuestionModel.question_id)
    )
    if status is not None:
        stmt = stmt.where(OpenQuestionModel.status == status)
    wanted = {(k.value, r) for k, r in targets}
    repo = OpenQuestionRepository(session)
    out: dict[tuple[str, str], list[OpenQuestion]] = {}
    for kind, ref, model in session.execute(stmt).all():
        key = (kind, ref)
        if key not in wanted:
            continue
        bucket = out.setdefault(key, [])
        if all(q.question_id != model.question_id for q in bucket):
            bucket.append(repo._to_domain(model))
    return out


def linked_questions(
    session: Session,
    project_id: ProjectId,
    *,
    target_kind: QuestionLinkKind,
    target_ref: str,
    status: QuestionStatus | None = None,
) -> list[QuestionHintPayload]:
    """Вопросы, ссылающиеся на цель; для документа — и на любую его секцию.

    Обратная навигация «задача/документ → вопросы». Рёбра — и прежней таблицы
    ``open_question_link``, и графа (``relate``, REL-019). Запись —
    ``question_id``, ``title``, ``status``, ``priority`` и ``relation``;
    открытые первыми, вопрос с несколькими рёбрами к цели — один раз, с самым
    сильным отношением (``blocks`` раньше ``about``).
    """
    conds = [(QuestionLinkModel.to_kind == target_kind) & (QuestionLinkModel.to_ref == target_ref)]
    if target_kind is QuestionLinkKind.DOCUMENT:
        conds.append(
            (QuestionLinkModel.to_kind == QuestionLinkKind.SECTION)
            & QuestionLinkModel.to_ref.startswith(f"{target_ref}#", autoescape=True)
        )
    legacy = session.execute(
        select(OpenQuestionModel.question_id, QuestionLinkModel.relation)
        .join(QuestionLinkModel, QuestionLinkModel.question_row_id == OpenQuestionModel.row_id)
        .where(OpenQuestionModel.project_id == project_id, or_(*conds))
    )
    pairs = [*legacy.tuples(), *_graph_questions(session, project_id, target_kind, target_ref)]
    relation_of: dict[str, str] = {}
    for question_id, relation in sorted(pairs, key=lambda pair: _relation_rank(pair[1])):
        relation_of.setdefault(question_id, relation)
    stmt = (
        select(OpenQuestionModel)
        .where(
            OpenQuestionModel.project_id == project_id,
            OpenQuestionModel.question_id.in_(relation_of),
        )
        .order_by(OpenQuestionModel.question_id)
    )
    if status is not None:
        stmt = stmt.where(OpenQuestionModel.status == status)
    out = [_hint_entry(m, relation_of[m.question_id]) for m in session.scalars(stmt)]
    out.sort(key=lambda e: e["status"] != QuestionStatus.OPEN.value)
    return out


#: Сильное отношение раньше слабого; отношения проектных типов — в конце.
_RELATION_ORDER = (
    QuestionRelation.BLOCKS.value,
    QuestionRelation.ABOUT.value,
    QuestionRelation.ADDRESSED_BY.value,
    QuestionRelation.RESOLVED_BY.value,
    QuestionRelation.SEE_ALSO.value,
)


def _relation_rank(relation: str) -> int:
    known = relation in _RELATION_ORDER
    return _RELATION_ORDER.index(relation) if known else len(_RELATION_ORDER)


def _graph_questions(
    session: Session, project_id: ProjectId, target_kind: QuestionLinkKind, target_ref: str
) -> list[tuple[str, str]]:
    """Вопросы цели из графа: (``question_id``, отношение словарём ``QuestionRelation``)."""
    target = EntityRef(RefKind(target_kind.value), target_ref)
    if target.kind not in ENTITY_KINDS:  # code/url — литералы, строки в БД у них нет
        return []
    refs = [target]
    if target.kind is RefKind.DOCUMENT:
        anchors = session.scalars(
            select(SectionModel.anchor)
            .join(DocumentModel, DocumentModel.row_id == SectionModel.document_id)
            .where(DocumentModel.project_id == project_id, DocumentModel.doc_key == target_ref)
        )
        refs += [EntityRef(RefKind.SECTION, f"{target_ref}#{anchor}") for anchor in anchors]
    found = relation_service.neighbours(
        session, project_id=project_id, refs=refs, kind=RefKind.QUESTION
    )
    see_also = QuestionRelation.SEE_ALSO.value
    return [(key, see_also if type_ == "relates_to" else type_) for key, type_ in found]


def open_questions_for_context(
    session: Session,
    project_id: ProjectId,
    *,
    target_kind: QuestionLinkKind | None,
    target_ref: str | None,
    limit: int,
) -> list[QuestionHintPayload]:
    """Открытые вопросы для ``context_get.hints.open_questions``.

    Сначала — связанные с целью (:func:`linked_questions`), затем добор
    срочными (critical/high) по проекту с ``relation=None``.
    """
    picked: list[QuestionHintPayload] = []
    if target_kind is not None and target_ref is not None:
        picked = linked_questions(
            session,
            project_id,
            target_kind=target_kind,
            target_ref=target_ref,
            status=QuestionStatus.OPEN,
        )
    seen = {str(e["question_id"]) for e in picked}
    if len(picked) < limit:
        urgent = session.execute(
            select(OpenQuestionModel)
            .where(
                OpenQuestionModel.project_id == project_id,
                OpenQuestionModel.status == QuestionStatus.OPEN,
                OpenQuestionModel.priority.in_(_URGENT_PRIORITIES),
            )
            .order_by(OpenQuestionModel.question_id)
        ).scalars()
        ranked = sorted(urgent, key=lambda m: _URGENT_PRIORITIES.index(m.priority))
        for model in ranked:
            if model.question_id not in seen:
                seen.add(model.question_id)
                picked.append(_hint_entry(model, None))
    return picked[:limit]


_URGENT_PRIORITIES = (Priority.CRITICAL, Priority.HIGH)


def _hint_entry(
    model: OpenQuestionModel, relation: QuestionRelation | str | None
) -> QuestionHintPayload:
    return {
        "question_id": model.question_id,
        "title": model.title,
        "status": model.status,
        "priority": model.priority,
        "relation": relation,
    }


def answered_by_tasks(session: Session, project_id: ProjectId) -> list[AnsweredQuestionPayload]:
    """Открытые вопросы, все задачи ``addressed_by`` которых сделаны.

    Задача, заведённая под вопрос (``task create --addresses``), закрыта —
    значит, ответ, скорее всего, уже есть, а вопрос забыли закрыть. Вопрос
    попадает сюда, только если у него есть хотя бы одна такая задача и **все**
    они в статусе ``done``; отсутствующая в БД задача считается несделанной —
    по висячей ссылке ответ не выведешь.
    """
    done = equivalent_task_statuses(TaskStatus.DONE)
    tasks_of: dict[str, list[str]] = {}
    for question, task in relation_service.edges(
        session,
        project_id=project_id,
        type_name=QuestionRelation.ADDRESSED_BY.value,
        from_kind=RefKind.QUESTION,
        to_kinds=frozenset({RefKind.TASK}),
    ):
        tasks_of.setdefault(question.key, []).append(task.key)
    open_questions = session.execute(
        select(OpenQuestionModel.question_id, OpenQuestionModel.title)
        .where(
            OpenQuestionModel.project_id == project_id,
            OpenQuestionModel.status == QuestionStatus.OPEN,
            OpenQuestionModel.question_id.in_(tasks_of),
        )
        .order_by(OpenQuestionModel.question_id)
    ).tuples()
    by_question = {qid: (title, sorted(tasks_of[qid])) for qid, title in open_questions}
    if not by_question:
        return []
    task_ids = {t for _title, tasks in by_question.values() for t in tasks}
    status_of = dict(
        session.execute(
            select(TaskModel.task_id, TaskModel.status).where(
                TaskModel.project_id == project_id, TaskModel.task_id.in_(task_ids)
            )
        ).all()
    )
    return [
        {"question_id": qid, "title": title, "tasks": tasks}
        for qid, (title, tasks) in by_question.items()
        if all(status_of.get(t) in done for t in tasks)
    ]
