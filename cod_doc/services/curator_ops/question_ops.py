"""Операции CURATOR_OPS над открытыми вопросами (сервис-владелец — ``question_service``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cod_doc.domain.entities import EntityKind, QuestionLinkKind, QuestionRelation
from cod_doc.services import question_service, revision_service

from ._base import ApplyContext, Args, CuratorOp, CuratorOpError

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

# --------------------------------------------------------------------- #
# question_link_retarget — перевесить ссылку открытого вопроса           #
# --------------------------------------------------------------------- #


def _question_row_id(session: Session, project_id: int, args: Args) -> int:
    question = question_service.get(session, project_id, str(args["question_id"]))
    if question is None or question.row_id is None:
        raise CuratorOpError(f"вопроса {args['question_id']!r} больше нет")
    return question.row_id


def _question_head(session: Session, project_id: int, args: Args) -> str | None:
    return revision_service.head_for_entity(
        session,
        EntityKind.QUESTION,
        _question_row_id(session, project_id, args),
        project_id=project_id,
    )


def _edge_kinds(args: Args) -> tuple[QuestionLinkKind, QuestionRelation]:
    try:
        return QuestionLinkKind(str(args["to_kind"])), QuestionRelation(str(args["relation"]))
    except ValueError as exc:
        raise CuratorOpError(str(exc)) from None


def _question_link_retarget_preview(session: Session, project_id: int, args: Args) -> str:
    kind, relation = _edge_kinds(args)
    links = question_service.list_links(session, _question_row_id(session, project_id, args))
    old = str(args["old"])
    if not any((e.to_kind, e.to_ref, e.relation) == (kind, old, relation) for e in links):
        raise CuratorOpError(f"у {args['question_id']} нет ссылки {kind.value}:{old}")
    return f"-{kind.value}:{old}\n+{kind.value}:{args['new']}\n"


def _question_link_retarget_apply(
    session: Session, project_id: int, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
    kind, relation = _edge_kinds(args)
    question_id = str(args["question_id"])
    reason = ctx.reason("question_link_retarget", f"{args['old']} → {args['new']}")
    detached = question_service.unlink(
        session,
        project_id=project_id,
        question_id=question_id,
        to_kind=kind,
        to_ref=str(args["old"]),
        relation=relation,
        author=author,
        reason=reason,
    )
    if not detached:
        raise CuratorOpError(f"у {question_id} нет ссылки {kind.value}:{args['old']}")
    question_service.link(
        session,
        project_id=project_id,
        question_id=question_id,
        to_kind=kind,
        to_ref=str(args["new"]),
        relation=relation,
        author=author,
        reason=reason,
    )
    return {"question_id": question_id, "new": args["new"]}


OPS: dict[str, CuratorOp] = {
    "question_link_retarget": CuratorOp(
        head=_question_head,
        apply=_question_link_retarget_apply,
        preview=_question_link_retarget_preview,
        head_kind="revision",
        subject_keys=("question_id",),
    ),
}
