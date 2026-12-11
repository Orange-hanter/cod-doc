"""PER-002: справочник ролей — уникальность имён, слияние, удаление, поиск (RFC 42 §3.1)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from sqlalchemy import select

from cod_doc.infra.db import make_session_factory
from cod_doc.infra.models import ActivityEventModel, PersonaModel, RelationModel
from cod_doc.services import entity_events, persona_service, relation_service
from cod_doc.services.persona_errors import PersonaError, PersonaNameTakenError
from tests.services.test_relation_service import W

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

AUTHOR = "human:tester"


@pytest.fixture
def w(engine_with_schema: Engine, tmp_path: Path) -> Iterator[W]:
    with make_session_factory(engine_with_schema)() as session:
        yield W(session, tmp_path)


def _create(
    w: W, key: str, title: str, kind: str = "human", aliases: list[str] | None = None
) -> PersonaModel:
    return persona_service.create(
        w.s, project_id=w.pid, key=key, title=title, kind=kind, aliases=aliases or [], author=AUTHOR
    )


def _relate(w: W, story: str, persona: str) -> None:
    relation_service.relate(
        w.s,
        project_id=w.pid,
        from_ref=f"story:{story}",
        type="relates_to",
        to_ref=f"persona:{persona}",
        author=AUTHOR,
    )


def _edges(s: Session, uid: str | None) -> list[RelationModel]:
    return list(
        s.scalars(
            select(RelationModel).where(
                (RelationModel.to_uid == uid) | (RelationModel.from_uid == uid)
            )
        )
    )


def test_alias_taken_by_another_persona_names_holder(w: W) -> None:
    _create(w, "head-chef", "Шеф-повар", aliases=["Шеф"])
    with pytest.raises(PersonaNameTakenError, match="head-chef") as exc:
        _create(w, "sous-chef", "Су-шеф", aliases=["шеф"])
    assert exc.value.holder == "head-chef"


def test_title_collision_is_case_insensitive(w: W) -> None:
    _create(w, "waiter", "Официант")
    with pytest.raises(PersonaNameTakenError, match="waiter"):
        _create(w, "waiter-2", "  ОФИЦИАНТ ")


def test_own_title_in_aliases_is_dropped(w: W) -> None:
    persona = _create(w, "chef", "Шеф", aliases=["шеф", "Chef", "chef ", ""])
    assert persona.aliases == ["Chef"]


def test_second_everyone_is_rejected(w: W) -> None:
    _create(w, "anyone", "Любой пользователь", kind="everyone")
    with pytest.raises(PersonaError, match="everyone"):
        _create(w, "all", "Все", kind="everyone")
    other = _create(w, "all", "Все")
    with pytest.raises(PersonaError, match="everyone"):
        persona_service.update(w.s, project_id=w.pid, key=other.key, kind="everyone", author=AUTHOR)


def test_bad_key_and_kind_are_rejected(w: W) -> None:
    with pytest.raises(PersonaError, match="ключ"):
        _create(w, "Head Chef", "Шеф")
    with pytest.raises(PersonaError, match="вид"):
        _create(w, "chef", "Шеф", kind="robot")


def test_merge_moves_edges_without_duplicates(w: W) -> None:
    dst = _create(w, "head-chef", "Шеф-повар")
    src = _create(w, "chef", "Шеф", aliases=["Chef"])
    _relate(w, "US-064", "head-chef")
    _relate(w, "US-064", "chef")
    _relate(w, "US-007", "chef")
    src_uid = src.uid

    with patch.object(entity_events, "publish_deleted", wraps=entity_events.publish_deleted) as spy:
        merged = persona_service.merge(
            w.s, project_id=w.pid, src_key="chef", dst_key="head-chef", author=AUTHOR
        )

    assert merged is dst
    assert persona_service.get(w.s, w.pid, "chef") is None
    assert merged.aliases == ["Шеф", "Chef"]
    assert _edges(w.s, src_uid) == []
    assert len(_edges(w.s, dst.uid)) == 2
    assert spy.call_args.args[3] == src_uid
    assert [c.story_count for c in persona_service.list_for_project(w.s, w.pid)] == [2]


def test_delete_with_edges_names_merge(w: W) -> None:
    _create(w, "chef", "Шеф")
    _relate(w, "US-064", "chef")
    with pytest.raises(PersonaError, match="merge"):
        persona_service.delete(w.s, project_id=w.pid, key="chef", author=AUTHOR)
    assert persona_service.get(w.s, w.pid, "chef") is not None


def test_delete_without_edges(w: W) -> None:
    _create(w, "chef", "Шеф")
    persona_service.delete(w.s, project_id=w.pid, key="chef", author=AUTHOR)
    assert w.s.scalars(select(PersonaModel)).all() == []
    kinds = set(w.s.scalars(select(ActivityEventModel.kind)))
    assert {"persona.created", "persona.deleted"} <= kinds


def test_resolve_by_key_title_alias_and_suggest(w: W) -> None:
    chef = _create(w, "head-chef", "Шеф-повар", aliases=["Шеф"])
    _create(w, "waiter", "Официант")
    for name in ("head-chef", "шеф-повар", " ШЕФ "):
        assert persona_service.resolve(w.s, w.pid, name) is chef
    assert persona_service.resolve(w.s, w.pid, "повар") is None
    assert persona_service.suggest(w.s, w.pid, "Официан") == ["Официант"]


def test_update_replaces_aliases_and_checks_names(w: W) -> None:
    _create(w, "waiter", "Официант")
    _create(w, "chef", "Шеф")
    with pytest.raises(PersonaNameTakenError, match="waiter"):
        persona_service.update(
            w.s, project_id=w.pid, key="chef", aliases=["официант"], author=AUTHOR
        )
    updated = persona_service.update(
        w.s, project_id=w.pid, key="chef", title="Шеф-повар", aliases=["Шеф"], author=AUTHOR
    )
    assert (updated.title, updated.aliases) == ("Шеф-повар", ["Шеф"])


def test_list_orders_by_title_and_counts_distinct_stories(w: W) -> None:
    _create(w, "waiter", "официант")
    _create(w, "chef", "Шеф")
    _create(w, "admin", "Администратор")
    _relate(w, "US-064", "chef")
    _relate(w, "US-007", "chef")
    relation_service.relate(
        w.s,
        project_id=w.pid,
        from_ref="task:ADO-001",
        type="relates_to",
        to_ref="persona:chef",
        author=AUTHOR,
    )
    rows = persona_service.list_for_project(w.s, w.pid)
    assert [(r.persona.key, r.story_count) for r in rows] == [
        ("admin", 0),
        ("waiter", 0),
        ("chef", 2),
    ]
