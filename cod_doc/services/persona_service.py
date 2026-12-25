"""PER-002 (RFC 42 §3.1, §3.4): справочник ролей проекта.

Роль адресуется ``persona:<key>``; ``title`` и каждый алиас уникальны в проекте
без регистра (``casefold``) вместе с ключами, чтобы ``resolve`` по любому
написанию находил ровно одну роль. Рёбра историй к ролям живут в ``relation``:
``merge`` пересобирает наборы acted_by/concerns историй через
``story_service.set_personas`` (инварианты RFC 42 §3.2), прочие рёбра переносит
``relation_service.relate`` (детерминированный uid ребра, дедупликация, ревизия
источника); удаление публикует ``EntityDeleted``, и подписчик снимает остаток рёбер.

Ревизий у роли нет, как у ``relation_type``: каждая запись — activity-событие
``persona.*`` той же транзакцией (ADO-040). Caller owns the transaction.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NamedTuple

from sqlalchemy import or_, select

from cod_doc.domain.entities import PersonaKind
from cod_doc.domain.relation_types import PERSONA_EDGE_TYPES
from cod_doc.domain.relations import ENTITY_KINDS, RefKind
from cod_doc.infra.models import PersonaModel, RelationModel, UserStoryModel
from cod_doc.services import activity_service, entity_events, relation_service
from cod_doc.services.entity_ref import describe
from cod_doc.services.persona_errors import (
    PersonaError,
    PersonaNameTakenError,
    PersonaNotFoundError,
)
from cod_doc.services.persona_lookup import all_for_project, fold, names_of
from cod_doc.services.persona_lookup import resolve as resolve
from cod_doc.services.persona_lookup import suggest as suggest
from cod_doc.services.story_service import StoryPersonasError
from cod_doc.services.story_service.personas import check_sets, set_personas

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

_KEY_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_SCOPE = "persona"


class PersonaCount(NamedTuple):
    persona: PersonaModel
    story_count: int


def _clean_aliases(title: str, aliases: Iterable[str]) -> list[str]:
    """Срезать пробелы, выкинуть пустые, повторы и совпадающие с собственным title."""
    seen = {fold(title)}
    out: list[str] = []
    for alias in aliases:
        clean = alias.strip()
        if clean and fold(clean) not in seen:
            seen.add(fold(clean))
            out.append(clean)
    return out


def _kind(kind: str) -> PersonaKind:
    try:
        return PersonaKind(kind)
    except ValueError:
        allowed = ", ".join(k.value for k in PersonaKind)
        raise PersonaError(f"неизвестный вид роли {kind!r}; допустимо: {allowed}") from None


def _title(title: str) -> str:
    clean = title.strip()
    if not clean:
        raise PersonaError("название роли не может быть пустым")
    return clean


def _check(
    session: Session,
    project_id: ProjectId,
    *,
    names: Sequence[str],
    kind: PersonaKind,
    exclude: Iterable[int] = (),
) -> None:
    """Имена не заняты другими ролями; ``everyone`` — одна на проект."""
    skip = set(exclude)
    others = [p for p in all_for_project(session, project_id) if p.row_id not in skip]
    taken = {fold(n): p for p in others for n in names_of(p)}
    for name in names:
        if (holder := taken.get(fold(name))) is not None:
            raise PersonaNameTakenError(name, holder.key, holder.title)
    if kind is PersonaKind.EVERYONE:
        for p in others:
            if p.kind == PersonaKind.EVERYONE.value:
                raise PersonaError(f"роль вида everyone в проекте уже есть: {p.key} («{p.title}»)")


def _emit(
    session: Session,
    project_id: ProjectId,
    op: str,
    key: str,
    author: str,
    payload: Mapping[str, object],
) -> None:
    activity_service.emit_for_write(
        session,
        project_id,
        f"persona.{op}",
        author,
        scope_kind=_SCOPE,
        scope_id=key,
        payload={"key": key, **payload},
        summary=f"Persona {key} {op}",
    )


def _edges(session: Session, project_id: ProjectId, uid: str | None) -> list[RelationModel]:
    """Рёбра роли в обе стороны: ``relates_to`` симметричен и мог лечь от роли."""
    if uid is None:
        return []
    return list(
        session.scalars(
            select(RelationModel)
            .where(
                RelationModel.project_id == project_id,
                or_(RelationModel.from_uid == uid, RelationModel.to_uid == uid),
            )
            .order_by(RelationModel.row_id)
        )
    )


def get(session: Session, project_id: ProjectId, key: str) -> PersonaModel | None:
    return session.scalars(
        select(PersonaModel).where(PersonaModel.project_id == project_id, PersonaModel.key == key)
    ).first()


def _require(session: Session, project_id: ProjectId, key: str) -> PersonaModel:
    persona = get(session, project_id, key)
    if persona is None:
        raise PersonaNotFoundError(f"роль {key!r} не найдена")
    return persona


def list_for_project(session: Session, project_id: ProjectId) -> list[PersonaCount]:
    """Роли по названию; ``story_count`` — число историй с любым ребром к роли."""
    personas = all_for_project(session, project_id)
    stories: dict[str, set[str]] = {p.uid: set() for p in personas if p.uid}
    rows = session.execute(
        select(
            RelationModel.from_kind,
            RelationModel.from_uid,
            RelationModel.to_kind,
            RelationModel.to_uid,
        ).where(
            RelationModel.project_id == project_id,
            or_(RelationModel.to_kind == _SCOPE, RelationModel.from_kind == _SCOPE),
        )
    )
    story = RefKind.STORY.value
    for from_kind, from_uid, to_kind, to_uid in rows:
        if from_kind == story and to_uid in stories:
            stories[to_uid].add(from_uid)
        elif to_kind == story and to_uid is not None and from_uid in stories:
            stories[from_uid].add(to_uid)
    personas.sort(key=lambda p: (p.title.casefold(), p.key))
    return [PersonaCount(p, len(stories.get(p.uid or "", ()))) for p in personas]


def create(
    session: Session,
    *,
    project_id: ProjectId,
    key: str,
    title: str,
    kind: str,
    aliases: Iterable[str] = (),
    description: str | None = None,
    author: str,
) -> PersonaModel:
    if not _KEY_RE.fullmatch(key):
        raise PersonaError(f"ключ роли {key!r}: 1–64 символа [a-z0-9-], первый — не дефис")
    clean_title = _title(title)
    persona_kind = _kind(kind)
    clean_aliases = _clean_aliases(clean_title, aliases)
    _check(
        session,
        project_id,
        names=[key, clean_title, *clean_aliases],
        kind=persona_kind,
    )
    persona = PersonaModel(
        project_id=project_id,
        key=key,
        title=clean_title,
        kind=persona_kind.value,
        aliases=clean_aliases,
        description=(description or "").strip() or None,
    )
    session.add(persona)
    session.flush()
    _emit(
        session,
        project_id,
        "created",
        key,
        author,
        {"title": clean_title, "kind": persona_kind.value, "aliases": clean_aliases},
    )
    return persona


def update(
    session: Session,
    *,
    project_id: ProjectId,
    key: str,
    title: str | None = None,
    kind: str | None = None,
    aliases: Iterable[str] | None = None,
    description: str | None = None,
    author: str,
) -> PersonaModel:
    """Поменять переданные поля; ``aliases`` заменяет список, ``description=""`` — стирает."""
    persona = _require(session, project_id, key)
    new_title = _title(title) if title is not None else persona.title
    new_kind = _kind(kind) if kind is not None else PersonaKind(persona.kind)
    new_aliases = _clean_aliases(new_title, persona.aliases if aliases is None else aliases)
    new_description = persona.description if description is None else description.strip() or None
    _check(
        session,
        project_id,
        names=[new_title, *new_aliases],
        kind=new_kind,
        exclude=[persona.row_id],
    )
    changes = {
        name: value
        for name, value in (
            ("title", new_title),
            ("kind", new_kind.value),
            ("aliases", new_aliases),
            ("description", new_description),
        )
        if getattr(persona, name) != value
    }
    if not changes:
        return persona
    for name, value in changes.items():
        setattr(persona, name, value)
    persona.last_updated = datetime.now(UTC)
    session.flush()
    _emit(session, project_id, "updated", key, author, changes)
    return persona


def delete(session: Session, *, project_id: ProjectId, key: str, author: str) -> None:
    """Удалить роль без рёбер; роль с рёбрами сливают в другую (``merge``)."""
    persona = _require(session, project_id, key)
    if edges := _edges(session, project_id, persona.uid):
        raise PersonaError(
            f"у роли {key} есть связи ({len(edges)}): удалить можно только роль без рёбер — "
            f"перенесите их в другую роль через merge {key} <роль>"
        )
    _emit(session, project_id, "deleted", key, author, {"title": persona.title})
    entity_events.publish_deleted(
        session, project_id, RefKind.PERSONA, persona.uid, key=key, author=author
    )
    session.delete(persona)
    session.flush()


def _story_sets(
    session: Session, project_id: ProjectId, persona_uid: str | None
) -> dict[str, dict[str, list[PersonaModel]]]:
    """Наборы acted_by/concerns (в порядке рёбер) каждой истории с таким ребром к роли."""
    touching = select(RelationModel.from_uid).where(
        RelationModel.project_id == project_id,
        RelationModel.to_uid == persona_uid,
        RelationModel.type.in_(PERSONA_EDGE_TYPES),
    )
    rows = session.execute(
        select(UserStoryModel.story_id, RelationModel.type, PersonaModel)
        .join(RelationModel, RelationModel.from_uid == UserStoryModel.uid)
        .join(PersonaModel, PersonaModel.uid == RelationModel.to_uid)
        .where(
            UserStoryModel.project_id == project_id,
            RelationModel.project_id == project_id,
            RelationModel.type.in_(PERSONA_EDGE_TYPES),
            RelationModel.from_uid.in_(touching),
        )
        .order_by(UserStoryModel.story_id, RelationModel.row_id)
    )
    out: dict[str, dict[str, list[PersonaModel]]] = {}
    for story_id, type_name, persona in rows:
        out.setdefault(story_id, {t: [] for t in PERSONA_EDGE_TYPES})[type_name].append(persona)
    return out


def _merge_story_sets(
    session: Session, project_id: ProjectId, src: PersonaModel, dst: PersonaModel, author: str
) -> None:
    """``src`` → ``dst`` в наборах историй через ``set_personas``, а не по ребру.

    Поштучный перенос оставлял ``dst`` в обоих наборах или правило системы без
    адресата. Сначала проверяются все истории, потом пишется: отказ одной
    истории валит слияние до первой записи.
    """
    plans: list[tuple[str, list[PersonaModel], list[PersonaModel]]] = []
    for story_id, sets in _story_sets(session, project_id, src.uid).items():
        actors = list(dict.fromkeys(dst if p is src else p for p in sets["acted_by"]))
        # dst в обоих наборах остаётся исполнителем.
        addressees = [
            p
            for p in dict.fromkeys(dst if p is src else p for p in sets["concerns"])
            if p not in actors
        ]
        try:
            check_sets(story_id, actors, addressees)
        except StoryPersonasError as exc:
            raise PersonaError(f"слияние {src.key} → {dst.key} невозможно: {exc}") from exc
        plans.append((story_id, actors, addressees))
    for story_id, actors, addressees in plans:
        set_personas(
            session,
            project_id=project_id,
            story_id=story_id,
            acted_by=[p.key for p in actors],
            concerns=[p.key for p in addressees],
            author=author,
        )


def merge(
    session: Session, *, project_id: ProjectId, src_key: str, dst_key: str, author: str
) -> PersonaModel:
    """Рёбра ``src`` — на ``dst`` без дублей, имена ``src`` — в алиасы ``dst``, ``src`` удаляется."""
    if src_key == dst_key:
        raise PersonaError(f"роль {src_key} нельзя слить сама с собой")
    src = _require(session, project_id, src_key)
    dst = _require(session, project_id, dst_key)
    _merge_story_sets(session, project_id, src, dst, author)
    rows = _edges(session, project_id, src.uid)
    ends = {
        (RefKind(kind), uid)
        for row in rows
        for kind, uid in ((row.from_kind, row.from_uid), (row.to_kind, row.to_uid))
        if uid is not None and uid != src.uid and RefKind(kind) in ENTITY_KINDS
    }
    known = describe(session, project_id, ends)
    me = f"{_SCOPE}:{dst.key}"
    moved = 0
    for row in rows:
        outgoing = row.from_uid == src.uid
        other_kind, other_uid = (
            (row.to_kind, row.to_uid) if outgoing else (row.from_kind, row.from_uid)
        )
        if other_uid is not None and other_uid == dst.uid:
            continue  # ребро между src и dst стало бы петлёй
        hit = known.get(other_uid) if other_uid else None
        other_key = hit.key if hit else (row.to_key if outgoing else None)
        if other_key is None:
            continue  # конец уже удалён: ребро снимет EntityDeleted
        other = f"{other_kind}:{other_key}"
        # relate находит уже существующее у dst ребро и не дублирует его.
        relation_service.relate(
            session,
            project_id=project_id,
            from_ref=me if outgoing else other,
            type=row.type,
            to_ref=other if outgoing else me,
            author=author,
            note=row.note,
            via_personas=True,
        )
        moved += 1
    dst.aliases = _clean_aliases(dst.title, [*dst.aliases, src.title, *src.aliases])
    dst.last_updated = datetime.now(UTC)
    _emit(
        session,
        project_id,
        "merged",
        dst.key,
        author,
        {"from": src.key, "edges": moved, "aliases": dst.aliases},
    )
    entity_events.publish_deleted(
        session, project_id, RefKind.PERSONA, src.uid, key=src.key, author=author
    )
    session.delete(src)
    session.flush()
    return dst
