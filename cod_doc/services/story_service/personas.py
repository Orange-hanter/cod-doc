"""PER-003 (RFC 42 §3.2, §3.6): исполнители и адресаты истории — рёбра acted_by/concerns.

Набор ролей задаётся целиком: инварианты (исполнитель есть, роль не в обоих
наборах, у правила системы есть адресат) проверяются на весь набор, поэтому
общий ``relate`` эти типы без ``via_personas=True`` не пишет.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Protocol, TypedDict

from sqlalchemy import select

from cod_doc.domain.entities import EntityKind, PersonaKind
from cod_doc.domain.relation_types import PERSONA_EDGE_TYPES
from cod_doc.infra.models import PersonaModel, RelationModel, UserStoryModel
from cod_doc.services import activity_service, persona_lookup, relation_service, search_service

from ._internals import _diff, _require_story
from ._types import StoryPersonasError

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from sqlalchemy.orm import Session

_MAX_PERSONA_TEXT = 128  # user_story.persona — String(128)


def _resolve(session: Session, project_id: int, names: Sequence[str]) -> list[PersonaModel]:
    """Роли по ключу/названию/алиасу без повторов; все неизвестные имена — одной ошибкой."""
    found: list[PersonaModel] = []
    unknown: list[str] = []
    for name in names:
        persona = persona_lookup.resolve(session, project_id, name)
        if persona is None:
            hints = persona_lookup.suggest(session, project_id, name)
            unknown.append(f"{name!r}" + (f" (похожие: {', '.join(hints)})" if hints else ""))
        elif persona not in found:
            found.append(persona)
    if unknown:
        raise StoryPersonasError(f"неизвестная роль: {'; '.join(unknown)}")
    return found


def _current(session: Session, project_id: int, story_uid: str | None) -> dict[str, set[str]]:
    rows = session.execute(
        select(RelationModel.type, PersonaModel.key)
        .join(PersonaModel, PersonaModel.uid == RelationModel.to_uid)
        .where(
            RelationModel.project_id == project_id,
            RelationModel.from_uid == story_uid,
            RelationModel.type.in_(PERSONA_EDGE_TYPES),
        )
    )
    have: dict[str, set[str]] = {t: set() for t in PERSONA_EDGE_TYPES}
    for type_name, key in rows:
        have[type_name].add(key)
    return have


def _persona_text(actors: list[PersonaModel]) -> str:
    text = " / ".join(p.title for p in actors)
    if len(text) > _MAX_PERSONA_TEXT:
        text = text[: _MAX_PERSONA_TEXT - 1] + "…"
    return text


def _view(p: PersonaModel) -> dict[str, str]:
    return {"key": p.key, "title": p.title, "kind": p.kind}


def get_personas(
    session: Session, *, project_id: int, story_id: str
) -> dict[str, list[dict[str, str]]]:
    """Исполнители и адресаты истории в порядке рёбер: ``{"acted_by": [...], "concerns": [...]}``."""
    model = _require_story(session, story_id, project_id=project_id)
    rows = session.execute(
        select(RelationModel.type, PersonaModel)
        .join(PersonaModel, PersonaModel.uid == RelationModel.to_uid)
        .where(
            RelationModel.project_id == project_id,
            RelationModel.from_uid == model.uid,
            RelationModel.type.in_(PERSONA_EDGE_TYPES),
        )
        .order_by(RelationModel.row_id)
    )
    out: dict[str, list[dict[str, str]]] = {"acted_by": [], "concerns": []}
    for type_name, persona in rows:
        out[type_name].append(_view(persona))
    return out


def personas_by_story(
    session: Session, *, project_id: int, story_ids: Collection[str] | None = None
) -> dict[str, dict[str, list[dict[str, str]]]]:
    """``get_personas`` для историй проекта одним запросом: ``{story_id: {...}}``.

    ``story_ids`` сужает выборку; ``None`` — все истории. Истории без рёбер в
    словарь не попадают.
    """
    stmt = (
        select(UserStoryModel.story_id, RelationModel.type, PersonaModel)
        .join(RelationModel, RelationModel.from_uid == UserStoryModel.uid)
        .join(PersonaModel, PersonaModel.uid == RelationModel.to_uid)
        .where(
            UserStoryModel.project_id == project_id,
            RelationModel.project_id == project_id,
            RelationModel.type.in_(PERSONA_EDGE_TYPES),
        )
        .order_by(RelationModel.row_id)
    )
    if story_ids is not None:
        stmt = stmt.where(UserStoryModel.story_id.in_(story_ids))
    rows = session.execute(stmt)
    out: dict[str, dict[str, list[dict[str, str]]]] = {}
    for story_id, type_name, persona in rows:
        out.setdefault(story_id, {"acted_by": [], "concerns": []})[type_name].append(_view(persona))
    return out


class StoryRoles(TypedDict):
    persona: str
    acted_by: list[dict[str, str]]
    concerns: list[dict[str, str]]


class _StoryLike(Protocol):
    @property
    def story_id(self) -> str: ...
    @property
    def persona(self) -> str: ...


def role_labels(
    session: Session, *, project_id: int, stories: Sequence[_StoryLike]
) -> dict[str, StoryRoles]:
    """Роли историй с рёбер: ``{story_id: {"persona", "acted_by", "concerns"}}`` (PER-013).

    ``persona`` — названия исполнителей через « / ». Единственный откат на
    колонку ``user_story.persona``: у истории без исполнителя — её старый текст
    (проект без справочника, ненормализованная история). PER-015 удаляет откат здесь.
    """
    edges = personas_by_story(
        session, project_id=project_id, story_ids=[s.story_id for s in stories]
    )
    out: dict[str, StoryRoles] = {}
    for story in stories:
        roles = edges.get(story.story_id, {"acted_by": [], "concerns": []})
        label = " / ".join(p["title"] for p in roles["acted_by"]) or story.persona
        out[story.story_id] = StoryRoles(
            persona=label, acted_by=roles["acted_by"], concerns=roles["concerns"]
        )
    return out


def check_sets(
    story_id: str, actors: Sequence[PersonaModel], addressees: Sequence[PersonaModel]
) -> None:
    """Инварианты набора ролей истории; без записи — слияние ролей проверяет все истории до неё."""
    if not actors:
        raise StoryPersonasError(f"{story_id}: нужен хотя бы один исполнитель (acted_by)")
    if both := [p.title for p in actors if p in addressees]:
        raise StoryPersonasError(
            f"{story_id}: роль не бывает одновременно исполнителем и адресатом: " + ", ".join(both)
        )
    if not addressees and any(p.kind == PersonaKind.SYSTEM.value for p in actors):
        raise StoryPersonasError(
            f"{story_id}: правило системы требует адресата — укажите concerns: "
            "роль, в чьих интересах правило"
        )


def set_personas(
    session: Session,
    *,
    project_id: int,
    story_id: str,
    acted_by: Sequence[str],
    concerns: Sequence[str],
    author: str,
) -> dict[str, object]:
    """Заменить исполнителей и адресатов истории; повтор того же набора ничего не пишет."""
    model = _require_story(session, story_id, project_id=project_id)
    actors = _resolve(session, project_id, acted_by)
    addressees = _resolve(session, project_id, concerns)
    check_sets(model.story_id, actors, addressees)

    want = {"acted_by": [p.key for p in actors], "concerns": [p.key for p in addressees]}
    have = _current(session, project_id, model.uid)
    ref = f"story:{model.story_id}"
    changed = False
    for type_name, keys in want.items():
        for key in sorted(have[type_name] - set(keys)):
            relation_service.unrelate(
                session,
                project_id=project_id,
                from_ref=ref,
                type=type_name,
                to_ref=f"persona:{key}",
                author=author,
                via_personas=True,
            )
            changed = True
        for key in keys:
            if key not in have[type_name]:
                relation_service.relate(
                    session,
                    project_id=project_id,
                    from_ref=ref,
                    type=type_name,
                    to_ref=f"persona:{key}",
                    author=author,
                    via_personas=True,
                )
                changed = True

    # Переходное поле: текст роли выводится из acted_by, пока читатели не перешли на рёбра.
    old_text, new_text = model.persona, _persona_text(actors)
    text_changed = old_text != new_text
    changed = changed or text_changed
    if changed:
        model.persona = new_text
        model.last_updated = datetime.now(UTC)
        session.flush()
        search_service.index_story(session, model)
    if text_changed:
        activity_service.write_revision_and_emit_event(
            session,
            project_id=project_id,
            entity_kind=EntityKind.STORY,
            entity_id=model.row_id,
            author=author,
            diff=_diff("persona", old=old_text, new=new_text),
            reason=None,
            activity_kind="story.persona_changed",
            activity_scope_kind="story",
            activity_scope_id=model.story_id,
            activity_payload={"old_persona": old_text, "new_persona": new_text},
            activity_summary=f"Story {model.story_id}: persona {old_text!r} → {new_text!r}",
        )
    return {
        "story_id": model.story_id,
        "acted_by": [_view(p) for p in actors],
        "concerns": [_view(p) for p in addressees],
        "changed": changed,
    }
