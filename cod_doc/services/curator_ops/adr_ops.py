"""Операции CURATOR_OPS над ADR (сервис-владелец — ``adr_service``).

ADR создаётся только ``proposed`` и правится только пока ``proposed``: принять
его может человек обычным путём. Текстовых полей четыре (контекст, решение,
альтернативы, последствия) — ``args`` держат их раздельно, от этого зависят
строгие цитаты (ASI-041).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, NotRequired, TypedDict

from cod_doc.domain.entities import EntityKind
from cod_doc.domain.json_types import JsonValue  # noqa: TC001 — pydantic читает в рантайме
from cod_doc.domain.relations import RefKind, RefSyntaxError, parse_ref
from cod_doc.services import adr_service, entity_ref, relation_service, revision_service

from ._base import ApplyContext, CuratorOp, CuratorOpError, Op, Params, field_diff

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.infra.models import ADRModel

_TEXTS = {
    "context": "контекст решения",
    "decision": "решение",
    "alternatives": "рассмотренные альтернативы",
    "consequences": "последствия",
}
_TEXT_FIELDS = tuple(_TEXTS)


class _NoSubject(TypedDict):
    """Головы у операции нет — ``head`` не читает ни одного аргумента."""


class AdrCreateArgs(TypedDict):
    title: JsonValue
    context: NotRequired[JsonValue]
    decision: NotRequired[JsonValue]
    alternatives: NotRequired[JsonValue]
    consequences: NotRequired[JsonValue]
    resolves: NotRequired[JsonValue]


class AdrSubject(TypedDict):
    adr_id: JsonValue


class AdrUpdateArgs(AdrSubject):
    title: NotRequired[JsonValue]
    context: NotRequired[JsonValue]
    decision: NotRequired[JsonValue]
    alternatives: NotRequired[JsonValue]
    consequences: NotRequired[JsonValue]


class AdrCreatedResult(TypedDict):
    adr_id: str
    resolves: list[str]


class AdrChangedResult(TypedDict):
    adr_id: str
    changed: list[str]


def _text(args: Mapping[str, object], key: str) -> str | None:
    value = args.get(key)
    if value is not None and not isinstance(value, str):
        raise CuratorOpError(f"{key} — строка")
    return value


def _resolves(session: Session, project_id: ProjectId, args: AdrCreateArgs) -> list[str]:
    refs = args.get("resolves", [])
    if not isinstance(refs, list):
        raise CuratorOpError("resolves — список ссылок question:Q-NNN")
    for ref in refs:
        try:
            parsed = parse_ref(str(ref))
        except RefSyntaxError as exc:
            raise CuratorOpError(str(exc)) from None
        if parsed.kind is not RefKind.QUESTION:
            raise CuratorOpError(f"resolves {ref!r}: ADR закрывает только question:…")
        if entity_ref.resolve(session, project_id, parsed) is None:
            raise CuratorOpError(f"resolves {ref!r}: вопроса нет")
    return [str(r) for r in refs]


# --------------------------------------------------------------------- #
# adr_create — черновик решения (всегда proposed)                        #
# --------------------------------------------------------------------- #


def _no_head(session: Session, project_id: ProjectId, args: _NoSubject) -> str | None:
    return None


def _create_plan(
    session: Session, project_id: ProjectId, args: AdrCreateArgs
) -> tuple[str, list[str]]:
    title = args["title"]
    if not isinstance(title, str) or not title.strip():
        raise CuratorOpError("title — непустая строка")
    if not any((_text(args, f) or "").strip() for f in ("context", "decision")):
        raise CuratorOpError("нужен непустой context или decision")
    for f in _TEXT_FIELDS:
        _text(args, f)
    return title, _resolves(session, project_id, args)


def _adr_create_preview(session: Session, project_id: ProjectId, args: AdrCreateArgs) -> str:
    title, resolves = _create_plan(session, project_id, args)
    lines = [f"+ ADR (proposed): {title}"]
    for f in _TEXT_FIELDS:
        if value := _text(args, f):
            lines += [f"+ {f}:", *(f"+ {line}" for line in value.splitlines())]
    lines += [f"+ resolves: {ref}" for ref in resolves]
    return "\n".join(lines) + "\n"


def _adr_create_apply(
    session: Session, project_id: ProjectId, args: AdrCreateArgs, author: str, ctx: ApplyContext
) -> AdrCreatedResult:
    title, resolves = _create_plan(session, project_id, args)
    try:
        row = adr_service.create(
            session,
            project_id=project_id,
            title=title,
            status="proposed",
            author=author,
            context=_text(args, "context"),
            decision=_text(args, "decision"),
            alternatives=_text(args, "alternatives"),
            consequences=_text(args, "consequences"),
        )
        for ref in resolves:
            relation_service.relate(
                session,
                project_id=project_id,
                from_ref=f"adr:{row.adr_id}",
                type="resolves",
                to_ref=ref,
                author=author,
                note=ctx.reason("adr_create", row.adr_id),
            )
    except (ValueError, relation_service.RelationError) as exc:
        raise CuratorOpError(str(exc)) from None
    return {"adr_id": row.adr_id, "resolves": resolves}


# --------------------------------------------------------------------- #
# adr_update — поправить текст черновика                                 #
# --------------------------------------------------------------------- #


def _adr(session: Session, project_id: ProjectId, args: AdrSubject) -> ADRModel:
    row = adr_service.get(session, project_id, str(args["adr_id"]))
    if row is None:
        raise CuratorOpError(f"ADR {args['adr_id']!r} больше нет")
    return row


def _proposed(session: Session, project_id: ProjectId, args: AdrSubject) -> ADRModel:
    row = _adr(session, project_id, args)
    # adr_service.update на accepted молча возвращает строку, если поля совпали.
    if row.status != "proposed":
        raise CuratorOpError(
            f"{row.adr_id} в статусе {row.status}: ассистент правит только proposed"
        )
    return row


def _adr_head(session: Session, project_id: ProjectId, args: AdrSubject) -> str | None:
    row = _adr(session, project_id, args)
    return revision_service.head_for_entity(
        session, EntityKind.ADR, row.row_id, project_id=project_id
    )


def _update_changes(
    session: Session, project_id: ProjectId, args: AdrUpdateArgs
) -> tuple[ADRModel, dict[str, str]]:
    row = _proposed(session, project_id, args)
    changes = {}
    for field in ("title", *_TEXT_FIELDS):
        if field not in args:
            continue
        new = _text(args, field)
        if new is None or (field == "title" and not new.strip()):
            raise CuratorOpError(f"{field} — непустая строка")
        if new != (getattr(row, field) or ""):
            changes[field] = new
    if not changes:
        raise CuratorOpError(f"{row.adr_id}: нет изменений")
    return row, changes


def _adr_update_preview(session: Session, project_id: ProjectId, args: AdrUpdateArgs) -> str:
    row, changes = _update_changes(session, project_id, args)
    return "\n".join(
        field_diff(f"{row.adr_id}.{f}", getattr(row, f), new) for f, new in changes.items()
    )


def _adr_update_apply(
    session: Session, project_id: ProjectId, args: AdrUpdateArgs, author: str, ctx: ApplyContext
) -> AdrChangedResult:
    row, changes = _update_changes(session, project_id, args)
    try:
        adr_service.update(
            session,
            project_id=project_id,
            adr_id=row.adr_id,
            author=author,
            reason=ctx.reason("adr_update", row.adr_id),
            title=changes.get("title"),
            context=changes.get("context"),
            decision=changes.get("decision"),
            alternatives=changes.get("alternatives"),
            consequences=changes.get("consequences"),
        )
    except (ValueError, LookupError) as exc:  # ADRImmutableError, ADRNotFoundError
        raise CuratorOpError(str(exc)) from None
    return {"adr_id": row.adr_id, "changed": sorted(changes)}


OPS: dict[str, CuratorOp] = {
    "adr_create": Op(
        head_args=_NoSubject,
        args=AdrCreateArgs,
        head_fn=_no_head,
        apply_fn=_adr_create_apply,
        preview_fn=_adr_create_preview,
        head_kind="none",
        params=Params(
            {"title": "заголовок ADR"},
            {**_TEXTS, "resolves": "закрываемые вопросы: список question:Q-NNN"},
        ),
    ),
    "adr_update": Op(
        head_args=AdrSubject,
        args=AdrUpdateArgs,
        head_fn=_adr_head,
        apply_fn=_adr_update_apply,
        preview_fn=_adr_update_preview,
        head_kind="revision",
        params=Params({"adr_id": "id ADR"}, {"title": "новый заголовок", **_TEXTS}),
        subject_keys=("adr_id",),
    ),
}
