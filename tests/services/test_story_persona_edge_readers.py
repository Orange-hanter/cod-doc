"""PER-013 (RFC 42 §4.3, фаза B): читатели роли истории — рёбра acted_by/concerns."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import StoryLinkKind, StoryRelation
from cod_doc.infra.db import make_session_factory
from cod_doc.infra.models import UserStoryModel
from cod_doc.services import (
    context_service,
    persona_service,
    search_service,
    section_summary_service,
    story_service,
)
from cod_doc.services.story_service import StoryPersonasError
from tests._json import as_json
from tests.services.test_relation_service import W

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.engine import Engine

AUTHOR = "human:tester"


@pytest.fixture
def bare(engine_with_schema: Engine, tmp_path: Path) -> Iterator[W]:
    """Проект без справочника: у историй нет рёбер ролей."""
    with make_session_factory(engine_with_schema)() as session:
        yield W(session, tmp_path)


@pytest.fixture
def w(bare: W) -> W:
    for key, title, aliases in (
        ("venue-manager", "Управляющий", ["менеджер"]),
        ("staff", "Сотрудник", ["персонал"]),
    ):
        persona_service.create(
            bare.s,
            project_id=bare.pid,
            key=key,
            title=title,
            kind="human",
            aliases=aliases,
            author=AUTHOR,
        )
    # Форма US-060: исполнитель — управляющий, адресат — сотрудник.
    for sid, acted, concerns in (
        ("US-064", ["venue-manager"], ["staff"]),
        ("US-100", ["venue-manager"], ["staff"]),
        ("US-007", ["staff"], []),
    ):
        story_service.set_personas(
            bare.s,
            project_id=bare.pid,
            story_id=sid,
            acted_by=acted,
            concerns=concerns,
            author=AUTHOR,
        )
    return bare


def _stories(w: W) -> list[UserStoryModel]:
    return list(w.s.scalars(select(UserStoryModel).order_by(UserStoryModel.story_id)))


def test_role_labels_from_edges(w: W) -> None:
    roles = story_service.role_labels(w.s, project_id=w.pid, stories=_stories(w))
    assert roles["US-064"]["persona"] == "Управляющий"
    assert [p["key"] for p in roles["US-064"]["acted_by"]] == ["venue-manager"]
    assert [p["title"] for p in roles["US-064"]["concerns"]] == ["Сотрудник"]


def test_story_without_edges_has_empty_label(bare: W) -> None:
    """PER-015: отката на текст колонки нет — подпись пуста."""
    roles = story_service.role_labels(bare.s, project_id=bare.pid, stories=_stories(bare))
    assert as_json(roles)["US-007"] == {"persona": "", "acted_by": [], "concerns": []}


@pytest.mark.parametrize("name", ["staff", "Сотрудник", "персонал"])
def test_list_filter_matches_actor_or_addressee(w: W, name: str) -> None:
    got = story_service.list_for_project(w.s, w.pid, persona=name)
    assert [s.story_id for s in got] == ["US-007", "US-064", "US-100"]


def test_list_filter_by_actor_only_role(w: W) -> None:
    got = story_service.list_for_project(w.s, w.pid, persona="менеджер")
    assert [s.story_id for s in got] == ["US-064", "US-100"]


def test_list_filter_unknown_role_suggests(w: W) -> None:
    with pytest.raises(StoryPersonasError, match="похожие: Сотрудник"):
        story_service.list_for_project(w.s, w.pid, persona="Сотрудниг")


def test_context_story_card_shows_both_roles(w: W) -> None:
    out = as_json(context_service.context_get(w.s, w.pid, "story", "US-064"))
    card = out["target_summary"]
    assert card["persona"] == "Управляющий"
    assert [p["title"] for p in card["acted_by"]] == ["Управляющий"]
    assert [p["title"] for p in card["concerns"]] == ["Сотрудник"]


def test_context_l1_linked_story_shows_both_roles(w: W) -> None:
    story_service.link(
        w.s,
        project_id=w.pid,
        story_id="US-064",
        to_kind=StoryLinkKind.TASK,
        to_ref="ADO-001",
        relation=StoryRelation.IMPLEMENTED_BY,
        author=AUTHOR,
    )
    out = as_json(context_service.context_get(w.s, w.pid, "task", "ADO-001"))
    (entry,) = out["related"]["stories"]
    assert [p["key"] for p in entry["acted_by"]] == ["venue-manager"]
    assert [p["key"] for p in entry["concerns"]] == ["staff"]


def test_dominant_persona_counts_actors_not_addressees(w: W) -> None:
    # Адресат «Сотрудник» встречается чаще (3 против 2), но не голосует.
    got = section_summary_service.dominant_personas(
        w.s, project_id=w.pid, story_ids=["US-007", "US-064", "US-100"]
    )
    assert got == ["Управляющий"]


def test_dominant_persona_empty_without_edges(bare: W) -> None:
    got = section_summary_service.dominant_personas(
        bare.s, project_id=bare.pid, story_ids=["US-007"]
    )
    assert got == []


def test_search_payload_indexes_role_titles(w: W) -> None:
    model = next(s for s in _stories(w) if s.story_id == "US-064")
    _title, body = search_service._story_payload(w.s, model)
    assert "Управляющий" in body
    assert "Сотрудник" in body
