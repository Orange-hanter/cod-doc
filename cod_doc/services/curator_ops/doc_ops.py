"""Операции CURATOR_OPS над документами (владельцы — ``doc_service``, ``doc_tree_service``)."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from cod_doc.domain.entities import EntityKind
from cod_doc.infra.models import SectionModel
from cod_doc.services import doc_service, doc_tree_service, revision_service

from ._base import ApplyContext, Args, CuratorOp, CuratorOpError

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

# --------------------------------------------------------------------- #
# link_retarget — сменить цель ссылки в теле секции                      #
# --------------------------------------------------------------------- #


def retarget_links(body: str, old: str, new: str) -> str:
    """Заменить цель ``old`` на ``new`` в markdown- и wiki-ссылках тела.

    Меняется только цель ссылки: ``](old)``, ``](old#якорь)``, ``[[old]]``,
    ``[[old|подпись]]``, ``[[old#якорь]]``. То же слово в обычном тексте не
    трогается — иначе правка ссылки переписала бы прозу.
    """
    target = re.escape(old)
    # Замена — функцией, а не строкой: строку re.sub читает как шаблон, и
    # ``\n``/``\1`` в новой цели (``docs\new.md``) стали бы переводом строки
    # или группой.
    body = re.sub(rf"\]\({target}(?=[)#\s])", lambda _m: f"]({new}", body)
    return re.sub(rf"\[\[{target}(?=[\]|#])", lambda _m: f"[[{new}", body)


def _section(session: Session, project_id: int, args: Args) -> SectionModel:
    doc = doc_service.get(session, project_id, str(args["doc_key"]))
    if doc is None or doc.row_id is None:
        raise CuratorOpError(f"документа {args['doc_key']!r} больше нет")
    section = session.execute(
        select(SectionModel).where(
            SectionModel.document_id == doc.row_id, SectionModel.anchor == str(args["anchor"])
        )
    ).scalar_one_or_none()
    if section is None:
        raise CuratorOpError(f"секции {args['doc_key']}#{args['anchor']} больше нет")
    return section


def _link_retarget_head(session: Session, project_id: int, args: Args) -> str | None:
    section = _section(session, project_id, args)
    return revision_service.head_for_entity(
        session, EntityKind.SECTION, section.row_id, project_id=project_id
    )


def _retargeted(section: SectionModel, args: Args) -> str:
    new_body = retarget_links(section.body, str(args["old"]), str(args["new"]))
    if new_body == section.body:
        raise CuratorOpError(f"в {args['doc_key']}#{args['anchor']} нет ссылки на {args['old']!r}")
    return new_body


def _link_retarget_preview(session: Session, project_id: int, args: Args) -> str:
    section = _section(session, project_id, args)
    return doc_service.section_diff(
        section.body,
        _retargeted(section, args),
        doc_key=str(args["doc_key"]),
        anchor=section.anchor,
    )


def _link_retarget_apply(
    session: Session, project_id: int, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
    section = _section(session, project_id, args)
    new_body = _retargeted(section, args)
    doc_service.patch_section(
        session,
        project_id=project_id,
        document_id=section.document_id,
        anchor=section.anchor,
        new_body=new_body,
        author=author,
        reason=ctx.reason("link_retarget", f"{args['old']} → {args['new']}"),
    )
    return {"doc_key": args["doc_key"], "anchor": args["anchor"], "new": args["new"]}


# --------------------------------------------------------------------- #
# doc_set_node — положить документ в раздел дерева                       #
# --------------------------------------------------------------------- #


def _document_id(session: Session, project_id: int, args: Args) -> int:
    doc = doc_service.get(session, project_id, str(args["doc_key"]))
    if doc is None or doc.row_id is None:
        raise CuratorOpError(f"документа {args['doc_key']!r} больше нет")
    return doc.row_id


def _doc_set_node_head(session: Session, project_id: int, args: Args) -> str | None:
    return revision_service.head_for_entity(
        session,
        EntityKind.DOCUMENT,
        _document_id(session, project_id, args),
        project_id=project_id,
    )


def _doc_set_node_preview(session: Session, project_id: int, args: Args) -> str:
    doc = doc_service.get(session, project_id, str(args["doc_key"]))
    if doc is None:
        raise CuratorOpError(f"документа {args['doc_key']!r} больше нет")
    node_key = str(args["node_key"])
    nodes = {n.row_id: n.node_key for n in doc_tree_service.list_nodes(session, project_id)}
    if node_key not in nodes.values():
        raise CuratorOpError(f"раздела {node_key!r} нет")
    old = nodes.get(doc.node_id, "inbox")
    if old == node_key:
        raise CuratorOpError(f"{args['doc_key']} уже лежит в {node_key!r}: нет изменений")
    return f"-node: {old}\n+node: {node_key}\n"


def _doc_set_node_apply(
    session: Session, project_id: int, args: Args, author: str, ctx: ApplyContext
) -> dict[str, Any]:
    _document_id(session, project_id, args)
    node = doc_tree_service.assign(
        session,
        project_id=project_id,
        doc_key=str(args["doc_key"]),
        node_key=str(args["node_key"]),
        author=author,
        reason=ctx.reason("doc_set_node", str(args["node_key"])),
    )
    return {"doc_key": args["doc_key"], "node_key": node.node_key if node else None}


OPS: dict[str, CuratorOp] = {
    "link_retarget": CuratorOp(
        head=_link_retarget_head,
        apply=_link_retarget_apply,
        preview=_link_retarget_preview,
        head_kind="revision",
        subject_keys=("doc_key", "anchor"),
    ),
    "doc_set_node": CuratorOp(
        head=_doc_set_node_head,
        apply=_doc_set_node_apply,
        preview=_doc_set_node_preview,
        head_kind="revision",
        subject_keys=("doc_key",),
    ),
}
