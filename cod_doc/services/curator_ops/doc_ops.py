"""Операции CURATOR_OPS над документами (владельцы — ``doc_service``, ``doc_tree_service``)."""

from __future__ import annotations

import hashlib
import re
from typing import TYPE_CHECKING, NamedTuple, NotRequired, TypedDict

from sqlalchemy import select

from cod_doc.domain.entities import EntityKind
from cod_doc.domain.json_types import JsonValue  # noqa: TC001 — pydantic читает в рантайме
from cod_doc.infra.models import SectionModel
from cod_doc.services import (
    comment_service,
    doc_service,
    doc_tree_service,
    markdown_parse,
    revision_service,
)
from cod_doc.services.doc_errors import SectionAlreadyExistsError

from ._base import ApplyContext, CuratorOp, CuratorOpError, Op, Params

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.entities import Section
    from cod_doc.domain.ids import ProjectId

_TOC_TOKEN_CHARS = 16
_DEFAULT_LEVEL = 2
_MAX_LEVEL = 6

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


class DocSubject(TypedDict):
    doc_key: JsonValue


class SectionSubject(DocSubject):
    anchor: JsonValue


class LinkRetargetArgs(SectionSubject):
    old: JsonValue
    new: JsonValue


class SectionPatchArgs(SectionSubject):
    new_body: JsonValue
    comment_ids: NotRequired[JsonValue]


class SetNodeArgs(DocSubject):
    node_key: JsonValue


class SectionAddArgs(DocSubject):
    heading: JsonValue
    body: JsonValue
    anchor: NotRequired[JsonValue]
    level: NotRequired[JsonValue]
    after_anchor: NotRequired[JsonValue]


class SectionResult(TypedDict):
    doc_key: JsonValue
    anchor: JsonValue


class LinkRetargetResult(SectionResult):
    new: JsonValue


class SetNodeResult(TypedDict):
    doc_key: JsonValue
    node_key: str | None


class SectionAddResult(SectionResult):
    position: int


class _SectionPlan(NamedTuple):
    document_id: int
    anchor: str
    heading: str
    level: int
    position: int


def _section(session: Session, project_id: ProjectId, args: SectionSubject) -> SectionModel:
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


def _section_head(session: Session, project_id: ProjectId, args: SectionSubject) -> str | None:
    section = _section(session, project_id, args)
    return revision_service.head_for_entity(
        session, EntityKind.SECTION, section.row_id, project_id=project_id
    )


def _retargeted(section: SectionModel, args: LinkRetargetArgs) -> str:
    new_body = retarget_links(section.body, str(args["old"]), str(args["new"]))
    if new_body == section.body:
        raise CuratorOpError(f"в {args['doc_key']}#{args['anchor']} нет ссылки на {args['old']!r}")
    return new_body


def _link_retarget_preview(session: Session, project_id: ProjectId, args: LinkRetargetArgs) -> str:
    section = _section(session, project_id, args)
    return doc_service.section_diff(
        section.body,
        _retargeted(section, args),
        doc_key=str(args["doc_key"]),
        anchor=section.anchor,
    )


def _link_retarget_apply(
    session: Session, project_id: ProjectId, args: LinkRetargetArgs, author: str, ctx: ApplyContext
) -> LinkRetargetResult:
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
# section_patch — заменить тело секции                                   #
# --------------------------------------------------------------------- #


def _patched_body(section: SectionModel, args: SectionPatchArgs) -> str:
    new_body = args.get("new_body")
    if not isinstance(new_body, str) or not new_body.strip():
        raise CuratorOpError("new_body — непустая строка")
    if new_body == section.body:
        raise CuratorOpError(f"{args['doc_key']}#{args['anchor']}: нет изменений")
    _comment_ids(args)
    return new_body


def _comment_ids(args: SectionPatchArgs) -> list[int]:
    """ASI-063: комментарии, учтённые правкой; в отпечаток предложения не входят."""
    comment_ids = args.get("comment_ids", [])
    if isinstance(comment_ids, list):
        ids = [c for c in comment_ids if type(c) is int]
        if len(ids) == len(comment_ids):
            return ids
    raise CuratorOpError("comment_ids — список целых id комментариев")


def _section_patch_preview(session: Session, project_id: ProjectId, args: SectionPatchArgs) -> str:
    section = _section(session, project_id, args)
    return doc_service.section_diff(
        section.body,
        _patched_body(section, args),
        doc_key=str(args["doc_key"]),
        anchor=section.anchor,
    )


def _section_patch_apply(
    session: Session, project_id: ProjectId, args: SectionPatchArgs, author: str, ctx: ApplyContext
) -> SectionResult:
    section = _section(session, project_id, args)
    # Проверка «нет изменений» повторяется: на равном теле patch_section молча
    # ничего не пишет, и approval стал бы approved без ревизии.
    doc_service.patch_section(
        session,
        project_id=project_id,
        document_id=section.document_id,
        anchor=section.anchor,
        new_body=_patched_body(section, args),
        author=author,
        reason=ctx.reason("section_patch", f"{args['doc_key']}#{args['anchor']}"),
    )
    # ASI-063: учтённые правкой комментарии закрывает применение — одинаково из веба,
    # CLI и MCP. Чужой документ и уже закрытые пропускаются: id пришли от модели.
    for cid in _comment_ids(args):
        c = comment_service.get(session, cid, project_id=project_id)
        if c is not None and c.document_id == section.document_id and c.status == "open":
            comment_service.update_status(
                session, project_id=project_id, comment_id=cid, new_status="applied",
                author=author,
            )  # fmt: skip
    return {"doc_key": args["doc_key"], "anchor": args["anchor"]}


# --------------------------------------------------------------------- #
# doc_set_node — положить документ в раздел дерева                       #
# --------------------------------------------------------------------- #


def _document_id(session: Session, project_id: ProjectId, args: DocSubject) -> int:
    doc = doc_service.get(session, project_id, str(args["doc_key"]))
    if doc is None or doc.row_id is None:
        raise CuratorOpError(f"документа {args['doc_key']!r} больше нет")
    return doc.row_id


def _doc_set_node_head(session: Session, project_id: ProjectId, args: DocSubject) -> str | None:
    return revision_service.head_for_entity(
        session,
        EntityKind.DOCUMENT,
        _document_id(session, project_id, args),
        project_id=project_id,
    )


def _doc_set_node_preview(session: Session, project_id: ProjectId, args: SetNodeArgs) -> str:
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
    session: Session, project_id: ProjectId, args: SetNodeArgs, author: str, ctx: ApplyContext
) -> SetNodeResult:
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


# --------------------------------------------------------------------- #
# section_add — добавить секцию в документ                               #
# --------------------------------------------------------------------- #


def _sections(
    session: Session, project_id: ProjectId, args: DocSubject
) -> tuple[int, list[Section]]:
    document_id = _document_id(session, project_id, args)
    return document_id, doc_service.get_sections(session, document_id, project_id=project_id)


def _section_add_head(session: Session, project_id: ProjectId, args: DocSubject) -> str | None:
    """Токен оглавления, а не ревизия: добавление секции ревизию DOCUMENT не пишет.

    Меняется при добавлении, удалении, переименовании якоря и перестановке
    секций — после них позиция вставки может стать неверной; правка тел его
    не трогает.
    """
    anchors = "\n".join(s.anchor for s in _sections(session, project_id, args)[1])
    return "toc:" + hashlib.sha256(anchors.encode("utf-8")).hexdigest()[:_TOC_TOKEN_CHARS]


def _section_add_plan(
    session: Session, project_id: ProjectId, args: SectionAddArgs
) -> _SectionPlan:
    """Проверить аргументы и посчитать якорь с позицией вставки."""
    document_id, sections = _sections(session, project_id, args)
    heading, body = args.get("heading"), args.get("body")
    if not isinstance(heading, str) or not heading.strip():
        raise CuratorOpError("heading — непустая строка")
    if not isinstance(body, str) or not body.strip():
        raise CuratorOpError("body — непустая строка")
    # Вычисленный якорь в args не дописывается: отпечаток считается по исходным args.
    anchor = str(args.get("anchor") or markdown_parse.slugify(heading))
    positions = {s.anchor: s.position for s in sections}
    if anchor in positions:
        raise CuratorOpError(f"якорь {args['doc_key']}#{anchor} уже занят")
    level = args.get("level", _DEFAULT_LEVEL)
    if type(level) is not int or not 1 <= level <= _MAX_LEVEL:
        raise CuratorOpError(f"level — целое от 1 до {_MAX_LEVEL}")
    after = args.get("after_anchor")
    if after is None:
        position = max(positions.values(), default=-1) + 1
    elif isinstance(after, str) and after in positions:
        # Не +1: add_section ставит строку после всех с позицией не больше
        # заявленной, а +1 унёс бы её за следующую секцию.
        # shortcut: при равных position (повторная вставка за тот же якорь) новая
        # секция встаёт за ранее вставленными; точно — вставка по рангу в doc_service.
        position = positions[after]
    else:
        raise CuratorOpError(f"секции {args['doc_key']}#{after} нет")
    return _SectionPlan(document_id, anchor, heading, level, position)


def _section_add_preview(session: Session, project_id: ProjectId, args: SectionAddArgs) -> str:
    # Сам add_section здесь звать нельзя: его SAVEPOINT на pysqlite внешним
    # rollback не откатывается (STO-022).
    _, anchor, heading, level, _ = _section_add_plan(session, project_id, args)
    diff = doc_service.section_create_diff(
        str(args["body"]), doc_key=str(args["doc_key"]), anchor=anchor
    )
    return f"+ заголовок (уровень {level}): {heading}\n{diff}"


def _section_add_apply(
    session: Session, project_id: ProjectId, args: SectionAddArgs, author: str, ctx: ApplyContext
) -> SectionAddResult:
    document_id, anchor, heading, level, position = _section_add_plan(session, project_id, args)
    try:
        doc_service.add_section(
            session,
            project_id=project_id,
            document_id=document_id,
            anchor=anchor,
            heading=heading,
            level=level,
            position=position,
            body=str(args["body"]),
            author=author,
            reason=ctx.reason("section_add", f"{args['doc_key']}#{anchor}"),
        )
    except SectionAlreadyExistsError as exc:
        raise CuratorOpError(str(exc)) from None
    return {"doc_key": args["doc_key"], "anchor": anchor, "position": position}


_DOC = "doc_key документа"
_ANCHOR = "якорь секции"

OPS: dict[str, CuratorOp] = {
    "link_retarget": Op(
        head_args=SectionSubject,
        args=LinkRetargetArgs,
        head_fn=_section_head,
        apply_fn=_link_retarget_apply,
        preview_fn=_link_retarget_preview,
        head_kind="revision",
        params=Params(
            {"doc_key": _DOC, "anchor": _ANCHOR, "old": "прежняя цель ссылки", "new": "новая цель"},
            {},
        ),
        subject_keys=("doc_key", "anchor"),
    ),
    "section_patch": Op(
        head_args=SectionSubject,
        args=SectionPatchArgs,
        head_fn=_section_head,
        apply_fn=_section_patch_apply,
        preview_fn=_section_patch_preview,
        head_kind="revision",
        params=Params(
            {"doc_key": _DOC, "anchor": _ANCHOR, "new_body": "новое тело секции целиком"},
            {"comment_ids": "id учтённых комментариев (целые)"},
        ),
        subject_keys=("doc_key", "anchor"),
    ),
    "section_add": Op(
        head_args=DocSubject,
        args=SectionAddArgs,
        head_fn=_section_add_head,
        apply_fn=_section_add_apply,
        preview_fn=_section_add_preview,
        head_kind="token",
        params=Params(
            {"doc_key": _DOC, "heading": "заголовок новой секции", "body": "тело секции"},
            {
                "anchor": "якорь (по умолчанию из заголовка)",
                "level": "уровень заголовка 1–6, по умолчанию 2",
                "after_anchor": "якорь секции, после которой вставить (по умолчанию в конец)",
            },
        ),
        subject_keys=("doc_key",),
    ),
    "doc_set_node": Op(
        head_args=DocSubject,
        args=SetNodeArgs,
        head_fn=_doc_set_node_head,
        apply_fn=_doc_set_node_apply,
        preview_fn=_doc_set_node_preview,
        head_kind="revision",
        params=Params({"doc_key": _DOC, "node_key": "ключ раздела дерева"}, {}),
        subject_keys=("doc_key",),
    ),
}
