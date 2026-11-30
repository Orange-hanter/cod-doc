"""Операции CURATOR_OPS над графом связей (владелец — ``relation_service``)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cod_doc.services import relation_service
from cod_doc.services.relation_service.edges import _prepare

from ._base import ApplyContext, Args, CuratorOp, CuratorOpError, check_keys

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


def _no_head(session: Session, project_id: int, args: Args) -> str | None:
    return None


def _note(args: Args) -> str | None:
    note = args.get("note")
    if note is not None and not isinstance(note, str):
        raise CuratorOpError("note — строка")
    return note


def _check(session: Session, project_id: int, args: Args) -> None:
    check_keys(args, required=("from_ref", "type", "to_ref"), optional=("note",))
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


def _relate_preview(session: Session, project_id: int, args: Args) -> str:
    _check(session, project_id, args)
    note = _note(args)
    return f"+ {args['from_ref']} —{args['type']}→ {args['to_ref']}\n" + (
        f"+ note: {note}\n" if note else ""
    )


def _relate_apply(
    session: Session, project_id: int, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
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


# Повтор того же ребра relate возвращает без записи и события — голова не нужна.
OPS: dict[str, CuratorOp] = {
    "relate": CuratorOp(
        head=_no_head,
        apply=_relate_apply,
        preview=_relate_preview,
        head_kind="none",
    ),
}
