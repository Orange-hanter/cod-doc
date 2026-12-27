"""Набор рёбер одного типа от сущности — читается и задаётся целиком (COR-054, COR-040).

Состав релиза и вехи — рёбра ``relation``, а не своя таблица-связь (RFC 39
§3.8). Здесь общее для обоих: разобрать ввод, прочитать наборы пачкой и
привести набор к нужному. Каждое ребро пишет ``relation_service`` — с ревизией
источника и событием.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.domain.relations import EntityRef, RefKind, RefSyntaxError, parse_ref
from cod_doc.infra.models import RelationModel
from cod_doc.services import relation_service
from cod_doc.services.entity_ref import ResolvedRef, describe, resolve_many

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def parse_targets(
    session: Session, project_id: ProjectId, raws: Iterable[str], kinds: Sequence[RefKind]
) -> tuple[list[EntityRef], list[str]]:
    """Концы набора в порядке ввода без повторов и список всех ошибок ввода.

    Ключ без вида (``COR-013``) ищется среди ``kinds``.
    """
    wanted: dict[str, list[EntityRef]] = {}
    problems: list[str] = []
    for raw in raws:
        if ":" not in raw:
            wanted[raw] = [EntityRef(kind, raw) for kind in kinds]
            continue
        try:
            ref = parse_ref(raw)
        except RefSyntaxError as exc:
            problems.append(str(exc))
            continue
        if ref.kind in kinds:
            wanted[raw] = [ref]
        else:
            problems.append(f"{raw}: допустимы только {', '.join(kinds)}")
    hits = resolve_many(session, project_id, [ref for refs in wanted.values() for ref in refs])
    found: dict[EntityRef, None] = {}
    for raw, refs in wanted.items():
        known = [ref for ref in refs if ref in hits]
        if not known:
            problems.append(f"{raw}: не найдено ({', '.join(kinds)})")
        found.update(dict.fromkeys(known))
    return list(found), problems


def read(
    session: Session, project_id: ProjectId, type_name: str, from_uids: Collection[str]
) -> dict[str, list[ResolvedRef]]:
    """uid источника → цели рёбер типа, по виду и ключу. Удалённых целей нет."""
    rows = session.execute(
        select(RelationModel.from_uid, RelationModel.to_kind, RelationModel.to_uid).where(
            RelationModel.project_id == project_id,
            RelationModel.type == type_name,
            RelationModel.from_uid.in_(from_uids),
            RelationModel.to_uid.is_not(None),
        )
    ).all()
    known = describe(
        session, project_id, {(RefKind(kind), uid) for _from, kind, uid in rows if uid is not None}
    )
    out: dict[str, list[ResolvedRef]] = {}
    for from_uid, _kind, uid in rows:
        if uid is not None and uid in known:
            out.setdefault(from_uid, []).append(known[uid])
    for targets in out.values():
        targets.sort(key=lambda hit: (hit.kind.value, hit.key))
    return out


def ref_of(hit: ResolvedRef) -> EntityRef:
    return EntityRef(hit.kind, hit.key)


def replace(
    session: Session,
    *,
    project_id: ProjectId,
    source: EntityRef,
    source_uid: str,
    type_name: str,
    wanted: Iterable[EntityRef],
    author: str,
) -> bool:
    """Привести набор к ``wanted``; ``False`` — он таким и был, записей нет."""
    goal = list(dict.fromkeys(wanted))
    have = [
        ref_of(hit)
        for hit in read(session, project_id, type_name, [source_uid]).get(source_uid, [])
    ]
    for ref in have:
        if ref not in goal:
            relation_service.unrelate(
                session,
                project_id=project_id,
                from_ref=str(source),
                type=type_name,
                to_ref=str(ref),
                author=author,
            )
    for ref in goal:
        if ref not in have:
            relation_service.relate(
                session,
                project_id=project_id,
                from_ref=str(source),
                type=type_name,
                to_ref=str(ref),
                author=author,
            )
    return set(have) != set(goal)
