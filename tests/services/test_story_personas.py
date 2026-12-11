"""PER-003: исполнители и адресаты истории — инварианты set_personas и запрет обхода (RFC 42)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func, select

from cod_doc.infra.db import make_session_factory
from cod_doc.infra.models import (
    ActivityEventModel,
    PersonaModel,
    RelationModel,
    RevisionModel,
    UserStoryModel,
)
from cod_doc.services import persona_service, relation_service, story_service
from cod_doc.services.persona_errors import PersonaError
from cod_doc.services.story_service import StoryPersonasError
from tests.services.test_relation_service import W

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

    from sqlalchemy.engine import Engine

AUTHOR = "human:tester"


@pytest.fixture
def w(engine_with_schema: Engine, tmp_path: Path) -> Iterator[W]:
    with make_session_factory(engine_with_schema)() as session:
        w = W(session, tmp_path)
        for key, title, kind, aliases in (
            ("head-chef", "Шеф-повар", "human", ["Шеф"]),
            ("sous-chef", "Су-шеф", "human", []),
            ("owner", "Владелец", "human", []),
            ("platform", "Команда платформы", "internal", []),
            ("system", "Система", "system", []),
        ):
            persona_service.create(
                session,
                project_id=w.pid,
                key=key,
                title=title,
                kind=kind,
                aliases=aliases,
                author=AUTHOR,
            )
        yield w


def _set(
    w: W, acted_by: Sequence[str], concerns: Sequence[str] = (), story: str = "US-064"
) -> dict[str, object]:
    return story_service.set_personas(
        w.s,
        project_id=w.pid,
        story_id=story,
        acted_by=acted_by,
        concerns=concerns,
        author=AUTHOR,
    )


def _edges(w: W) -> set[tuple[str, str]]:
    rows = w.s.execute(
        select(RelationModel.type, PersonaModel.key).join(
            PersonaModel, PersonaModel.uid == RelationModel.to_uid
        )
    )
    return {(t, k) for t, k in rows}


def _story(w: W, sid: str = "US-064") -> UserStoryModel:
    return w.s.scalars(select(UserStoryModel).where(UserStoryModel.story_id == sid)).one()


def _counts(w: W) -> tuple[int, int]:
    w.s.flush()
    return (
        w.s.scalar(select(func.count()).select_from(RevisionModel)) or 0,
        w.s.scalar(select(func.count()).select_from(ActivityEventModel)) or 0,
    )


def test_sets_both_edge_sets_and_derived_persona_text(w: W) -> None:
    before = _story(w).last_updated
    out = _set(w, ["Шеф-повар", "sous-chef"], ["owner"])
    assert _edges(w) == {
        ("acted_by", "head-chef"),
        ("acted_by", "sous-chef"),
        ("concerns", "owner"),
    }
    assert out["changed"] is True
    assert out["acted_by"] == [
        {"key": "head-chef", "title": "Шеф-повар", "kind": "human"},
        {"key": "sous-chef", "title": "Су-шеф", "kind": "human"},
    ]
    story = _story(w)
    assert story.persona == "Шеф-повар / Су-шеф"
    assert story.last_updated >= before
    w.s.flush()  # сессия без autoflush: событие лежит в ней до flush
    kinds = set(w.s.scalars(select(ActivityEventModel.kind)))
    assert "story.persona_changed" in kinds

    # Замена: лишнее снимается, недостающее добавляется.
    _set(w, ["sous-chef"], ["head-chef"])
    assert _edges(w) == {("acted_by", "sous-chef"), ("concerns", "head-chef")}
    assert _story(w).persona == "Су-шеф"


def test_second_identical_call_writes_nothing(w: W) -> None:
    _set(w, ["head-chef"], ["owner"])
    counts = _counts(w)
    out = _set(w, ["Шеф"], ["Владелец"])
    assert out["changed"] is False
    assert _counts(w) == counts


def test_long_persona_text_is_truncated_to_column(w: W) -> None:
    persona_service.update(w.s, project_id=w.pid, key="owner", title="В" * 200, author=AUTHOR)
    _set(w, ["owner"])
    assert len(_story(w).persona) == 128


def test_empty_acted_by_rejected(w: W) -> None:
    with pytest.raises(StoryPersonasError, match="исполнитель"):
        _set(w, [], ["owner"])


def test_same_persona_in_both_sets_rejected(w: W) -> None:
    with pytest.raises(StoryPersonasError, match="одновременно"):
        _set(w, ["head-chef"], ["Шеф"])


def test_system_actor_needs_concerns(w: W) -> None:
    with pytest.raises(StoryPersonasError, match="правило системы требует адресата"):
        _set(w, ["system"])
    assert _edges(w) == set()
    _set(w, ["system"], ["platform"])
    assert _edges(w) == {("acted_by", "system"), ("concerns", "platform")}


def test_unknown_name_suggests(w: W) -> None:
    with pytest.raises(StoryPersonasError, match="Су-шеф") as exc:
        _set(w, ["Су-шевф"])
    assert "неизвестная роль" in str(exc.value)


def test_resolves_alias(w: W) -> None:
    _set(w, ["шеф"])
    assert _edges(w) == {("acted_by", "head-chef")}


@pytest.mark.parametrize("type_name", ["acted_by", "concerns", "acts_in"])
def test_generic_relate_cannot_bypass(w: W, type_name: str) -> None:
    ends = ("persona:owner", "story:US-064")
    from_ref, to_ref = ends if type_name == "acts_in" else ends[::-1]
    with pytest.raises(relation_service.RelationError, match="story_set_personas"):
        relation_service.relate(
            w.s,
            project_id=w.pid,
            from_ref=from_ref,
            type=type_name,
            to_ref=to_ref,
            author=AUTHOR,
        )


def test_generic_unrelate_cannot_bypass(w: W) -> None:
    _set(w, ["head-chef"], ["owner"])
    with pytest.raises(relation_service.RelationError, match="story_set_personas"):
        relation_service.unrelate(
            w.s,
            project_id=w.pid,
            from_ref="story:US-064",
            type="acted_by",
            to_ref="persona:head-chef",
            author=AUTHOR,
        )
    assert ("acted_by", "head-chef") in _edges(w)


def test_merge_moves_persona_edges(w: W) -> None:
    _set(w, ["sous-chef"], ["owner"])
    _set(w, ["head-chef", "sous-chef"], story="US-007")
    persona_service.merge(
        w.s, project_id=w.pid, src_key="sous-chef", dst_key="head-chef", author=AUTHOR
    )
    rows = w.s.execute(
        select(UserStoryModel.story_id, RelationModel.type, PersonaModel.key)
        .join(RelationModel, RelationModel.from_uid == UserStoryModel.uid)
        .join(PersonaModel, PersonaModel.uid == RelationModel.to_uid)
    )
    assert set(rows) == {
        ("US-064", "acted_by", "head-chef"),
        ("US-064", "concerns", "owner"),
        ("US-007", "acted_by", "head-chef"),
    }


def _story_edges(w: W) -> set[tuple[str, str, str]]:
    rows = w.s.execute(
        select(UserStoryModel.story_id, RelationModel.type, PersonaModel.key)
        .join(RelationModel, RelationModel.from_uid == UserStoryModel.uid)
        .join(PersonaModel, PersonaModel.uid == RelationModel.to_uid)
    )
    return {(s, t, k) for s, t, k in rows}


def test_merge_into_addressee_keeps_dst_as_actor_only(w: W) -> None:
    _set(w, ["sous-chef"], ["head-chef", "owner"])
    persona_service.merge(
        w.s, project_id=w.pid, src_key="sous-chef", dst_key="head-chef", author=AUTHOR
    )
    assert _story_edges(w) == {
        ("US-064", "acted_by", "head-chef"),
        ("US-064", "concerns", "owner"),
    }
    assert _story(w).persona == "Шеф-повар"


def test_merge_into_system_without_concerns_fails_whole(w: W) -> None:
    _set(w, ["sous-chef"], ["owner"], story="US-007")  # валидна после слияния и идёт первой
    _set(w, ["sous-chef"], story="US-064")
    before = _story_edges(w)
    with pytest.raises(PersonaError, match=r"US-064.*правило системы требует адресата"):
        persona_service.merge(
            w.s, project_id=w.pid, src_key="sous-chef", dst_key="system", author=AUTHOR
        )
    assert persona_service.get(w.s, w.pid, "sous-chef") is not None
    assert _story_edges(w) == before
