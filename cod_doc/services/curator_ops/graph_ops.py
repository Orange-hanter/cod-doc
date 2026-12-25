"""Операции CURATOR_OPS над графом связей (владелец — ``relation_service``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, NamedTuple, NotRequired, TypedDict

from sqlalchemy import select

from cod_doc.domain.entities import EntityKind
from cod_doc.domain.json_types import JsonValue  # noqa: TC001 — pydantic читает в рантайме
from cod_doc.infra.models import OpenQuestionModel
from cod_doc.infra.models.scenarios import ScenarioModel
from cod_doc.services import (
    activity_service,
    entity_ref_service,
    finding_service,
    relation_service,
    revision_service,
)
from cod_doc.services.relation_service.edges import _prepare

from ._base import ApplyContext, CuratorOp, CuratorOpError, Op, Params

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.activity_service import RevisionAnnotatedPayload
    from cod_doc.services.finding_service import FindingPayload


class _NoSubject(TypedDict):
    """Головы у операции нет — ``head`` не читает ни одного аргумента."""


class RelateArgs(TypedDict):
    from_ref: JsonValue
    type: JsonValue
    to_ref: JsonValue
    note: NotRequired[JsonValue]


class FindingSubject(TypedDict):
    finding_uid: JsonValue


class FindingDismissArgs(FindingSubject):
    reason: JsonValue


class RevisionAnnotateArgs(TypedDict):
    revision_id: JsonValue
    summary: JsonValue
    questions: NotRequired[JsonValue]


class AnnotationResult(TypedDict):
    revision_id: str
    event_id: str


class _Annotation(NamedTuple):
    payload: RevisionAnnotatedPayload
    scope_kind: str
    scope_id: str


def _no_head(session: Session, project_id: ProjectId, args: _NoSubject) -> str | None:
    return None


def _note(args: RelateArgs) -> str | None:
    note = args.get("note")
    if note is not None and not isinstance(note, str):
        raise CuratorOpError("note — строка")
    return note


def _check(session: Session, project_id: ProjectId, args: RelateArgs) -> None:
    try:
        # shortcut: публичной проверки без записи нет, _prepare ничего не пишет;
        # заменить, когда relation_service её выставит.
        _prepare(
            session,
            project_id,
            str(args["from_ref"]),
            str(args["type"]),
            str(args["to_ref"]),
            writing=True,
        )
    except relation_service.RelationError as exc:
        raise CuratorOpError(str(exc)) from None


def _relate_preview(session: Session, project_id: ProjectId, args: RelateArgs) -> str:
    _check(session, project_id, args)
    note = _note(args)
    return f"+ {args['from_ref']} —{args['type']}→ {args['to_ref']}\n" + (
        f"+ note: {note}\n" if note else ""
    )


def _relate_apply(
    session: Session, project_id: ProjectId, args: RelateArgs, author: str, ctx: ApplyContext
) -> relation_service.EdgePayload:
    _check(session, project_id, args)
    try:
        edge = relation_service.relate(
            session,
            project_id=project_id,
            from_ref=str(args["from_ref"]),
            type=str(args["type"]),
            to_ref=str(args["to_ref"]),
            author=author,
            note=_note(args) or ctx.reason("relate"),
        )
    except relation_service.RelationError as exc:
        raise CuratorOpError(str(exc)) from None
    return relation_service.edge_to_dict(edge)


# --------------------------------------------------------------------- #
# finding_dismiss — у находок нет ревизий: голова — токен состояния      #
# --------------------------------------------------------------------- #


def _finding(session: Session, project_id: ProjectId, args: FindingSubject) -> FindingPayload:
    found = finding_service.get_finding(session, project_id, str(args["finding_uid"]))
    if found is None:
        raise CuratorOpError(f"находки {args['finding_uid']!r} нет")
    return found


def _finding_head(session: Session, project_id: ProjectId, args: FindingSubject) -> str | None:
    return f"finding:{_finding(session, project_id, args)['status']}"


def _dismissal(
    session: Session, project_id: ProjectId, args: FindingDismissArgs
) -> tuple[str, str]:
    reason = args["reason"]
    if not isinstance(reason, str) or not reason.strip():
        raise CuratorOpError("reason обязателен: решение должно быть объяснимо в журнале")
    found = _finding(session, project_id, args)
    if found["status"] != "open":
        raise CuratorOpError(f"находка {found['finding_uid']} в статусе {found['status']}, не open")
    return str(found["finding_uid"]), reason.strip()


def _finding_preview(session: Session, project_id: ProjectId, args: FindingDismissArgs) -> str:
    uid, reason = _dismissal(session, project_id, args)
    return f"- finding {uid}: open\n+ finding {uid}: dismissed ({reason})\n"


def _finding_apply(
    session: Session,
    project_id: ProjectId,
    args: FindingDismissArgs,
    author: str,
    ctx: ApplyContext,
) -> FindingPayload:
    uid, reason = _dismissal(session, project_id, args)
    try:
        return finding_service.dismiss_finding(
            session,
            project_id=project_id,
            finding_uid=uid,
            author=author,
            reason=ctx.reason("finding_dismiss", f"{uid}: {reason}"),
        )
    except ValueError as exc:
        raise CuratorOpError(str(exc)) from None


# --------------------------------------------------------------------- #
# revision_annotate — пояснение событием; ревизии неизменяемы            #
# --------------------------------------------------------------------- #

MAX_SUMMARY_CHARS = 2000
MAX_QUESTIONS = 5
_SCOPE_KINDS = {
    EntityKind.TASK: "task",
    EntityKind.STORY: "story",
    EntityKind.ADR: "adr",
    EntityKind.DOCUMENT: "doc",
    EntityKind.PLAN: "plan",
}


def annotation_scope(
    session: Session, project_id: ProjectId, kind: EntityKind, row_id: int
) -> tuple[str, str]:
    """Область события — сущность ревизии: у области ``revision`` нет репликации и ленты."""
    if kind in (EntityKind.QUESTION, EntityKind.SCENARIO):
        model, column, scope = (
            (OpenQuestionModel, OpenQuestionModel.question_id, "question")
            if kind is EntityKind.QUESTION
            else (ScenarioModel, ScenarioModel.scenario_id, "scenario")
        )
        key = session.execute(
            select(column).where(model.project_id == project_id, model.row_id == row_id)
        ).scalar_one_or_none()
        if key is not None:
            return scope, str(key)
    elif ref := entity_ref_service.resolve(session, project_id, [(kind, row_id)]).get(
        (kind, row_id)
    ):
        if kind is EntityKind.SECTION:
            return "section", f"{ref.ref}#{ref.anchor}"
        return _SCOPE_KINDS[kind], ref.ref
    raise CuratorOpError(f"сущность ревизии ({kind.value} #{row_id}) не найдена или без ключа")


def _annotation(session: Session, project_id: ProjectId, args: RevisionAnnotateArgs) -> _Annotation:
    summary, questions = args["summary"], args.get("questions", [])
    if not isinstance(summary, str) or not summary.strip() or len(summary) > MAX_SUMMARY_CHARS:
        raise CuratorOpError(f"summary — непустая строка до {MAX_SUMMARY_CHARS} символов")
    if (
        not isinstance(questions, list)
        or len(questions) > MAX_QUESTIONS
        or not all(isinstance(q, str) and q.strip() for q in questions)
    ):
        raise CuratorOpError(f"questions — до {MAX_QUESTIONS} непустых строк")
    revision = revision_service.get(session, str(args["revision_id"]), project_id=project_id)
    if revision is None:
        raise CuratorOpError(f"ревизии {args['revision_id']!r} нет")
    scope_kind, scope_id = annotation_scope(
        session, project_id, revision.entity_kind, revision.entity_id
    )
    payload: RevisionAnnotatedPayload = {
        "revision_id": revision.revision_id,
        "summary": summary,
        "questions": [str(q) for q in questions],
    }
    return _Annotation(payload, scope_kind, scope_id)


def _annotate_preview(session: Session, project_id: ProjectId, args: RevisionAnnotateArgs) -> str:
    payload, _, _ = _annotation(session, project_id, args)
    return "\n".join(
        [
            f"+ пояснение к {payload['revision_id']}: {payload['summary']}",
            *(f"+ вопрос: {q}" for q in payload["questions"]),
        ]
    )


def _annotate_apply(
    session: Session,
    project_id: ProjectId,
    args: RevisionAnnotateArgs,
    author: str,
    ctx: ApplyContext,
) -> AnnotationResult:
    payload, scope_kind, scope_id = _annotation(session, project_id, args)
    event = activity_service.emit_for_write(
        session,
        project_id,
        "revision.annotated",
        author,
        scope_kind=scope_kind,
        scope_id=scope_id,
        payload=payload,
        summary=f"Пояснение к ревизии {payload['revision_id']}",
    )
    return {"revision_id": payload["revision_id"], "event_id": event.id}


# Повтор того же ребра relate возвращает без записи и события — голова не нужна.
OPS: dict[str, CuratorOp] = {
    "relate": Op(
        head_args=_NoSubject,
        args=RelateArgs,
        head_fn=_no_head,
        apply_fn=_relate_apply,
        preview_fn=_relate_preview,
        head_kind="none",
        params=Params(
            {
                "from_ref": "откуда, kind:key (adr:ADR-001)",
                "type": "тип связи из словаря проекта",
                "to_ref": "куда, kind:key",
            },
            {"note": "пояснение к связи"},
        ),
    ),
    "finding_dismiss": Op(
        head_args=FindingSubject,
        args=FindingDismissArgs,
        head_fn=_finding_head,
        apply_fn=_finding_apply,
        preview_fn=_finding_preview,
        head_kind="token",
        params=Params({"finding_uid": "uid находки", "reason": "почему отклонить"}, {}),
        subject_keys=("finding_uid",),
    ),
    # Ревизия неизменяема, головы нет; повтор гасится отпечатком (pending -> duplicate).
    "revision_annotate": Op(
        head_args=_NoSubject,
        args=RevisionAnnotateArgs,
        head_fn=_no_head,
        apply_fn=_annotate_apply,
        preview_fn=_annotate_preview,
        head_kind="none",
        params=Params(
            {"revision_id": "id ревизии", "summary": "что и зачем изменено"},
            {"questions": "открытые вопросы к правке: список строк"},
        ),
    ),
}
