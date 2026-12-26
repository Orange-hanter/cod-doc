"""JSON-представление ответов `relation_service` — общее для MCP и CLI."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, TypedDict

from cod_doc.domain.relations import ENTITY_KINDS

if TYPE_CHECKING:
    from cod_doc.domain.relations import RefKind

    from ._types import RelationEdge, RelationTypeInfo, RelationView, VerifyReport


# Функциональная форма: ``from`` — ключевое слово.
EdgePayload = TypedDict(
    "EdgePayload",
    {
        "type": str,
        "from": str,
        "to": str,
        "edge_uid": str | None,
        "from_uid": str,
        "to_uid": str | None,
        "note": str | None,
        "resolved": bool,
        "reversed": bool,
        "created": bool,
    },
)


class RelationViewPayload(TypedDict):
    label: str
    type: str
    direction: Literal["out", "in"]
    other: str
    other_title: str | None
    source: str
    resolved: bool
    note: str | None


class RelationTypePayload(TypedDict):
    name: str
    inverse: str
    from_kinds: list[str]
    to_kinds: list[str]
    symmetric: bool
    acyclic: bool
    allow_forward: bool
    backend: str
    aliases: list[str]
    description: str
    builtin: bool
    deprecated: bool
    edges: int


class RelationVerifyPayload(TypedDict):
    checked: int
    resolved: int
    filled: int
    broken: list[str]


def edge_to_dict(edge: RelationEdge) -> EdgePayload:
    """Ребро как записано: канонический тип, направление хранения, оба конца."""
    return {
        "type": edge.type,
        "from": str(edge.from_ref),
        "to": str(edge.to_ref),
        "edge_uid": edge.uid,
        "from_uid": edge.from_uid,
        "to_uid": edge.to_uid,
        "note": edge.note,
        "resolved": edge.resolved,
        "reversed": edge.reversed,
        "created": edge.created,
    }


def view_to_dict(view: RelationView) -> RelationViewPayload:
    return {
        "label": view.label,
        "type": view.type,
        "direction": view.direction,
        "other": view.other_ref,
        "other_title": view.other_title,
        "source": view.source,
        "resolved": view.resolved,
        "note": view.note,
    }


def _kinds(kinds: frozenset[RefKind]) -> list[str]:
    """Полный набор видов сущностей — `["*"]`: двенадцать имён в каждой строке — шум."""
    return ["*"] if kinds == ENTITY_KINDS else sorted(k.value for k in kinds)


def type_info_to_dict(info: RelationTypeInfo) -> RelationTypePayload:
    t = info.type
    return {
        "name": t.name,
        "inverse": t.inverse,
        "from_kinds": _kinds(t.from_kinds),
        "to_kinds": _kinds(t.to_kinds),
        "symmetric": t.symmetric,
        "acyclic": t.acyclic,
        "allow_forward": t.allow_forward,
        "backend": t.backend,
        "aliases": sorted(t.aliases),
        "description": t.description,
        "builtin": info.builtin,
        "deprecated": info.deprecated,
        "edges": info.edges,
    }


def report_to_dict(report: VerifyReport) -> RelationVerifyPayload:
    return {
        "checked": report.checked,
        "resolved": report.resolved,
        "filled": report.filled,
        "broken": report.broken,
    }
