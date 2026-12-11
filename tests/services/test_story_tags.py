"""PER-004: теги истории — set_tags/get_tags и MCP story_tag_set (RFC 42 §3.3)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from mcp.server.fastmcp import FastMCP
from sqlalchemy import func, select

from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import (
    ActivityEventModel,
    RevisionModel,
    StoryTagModel,
    TagModel,
)
from cod_doc.services import story_service
from cod_doc.services.validation import ValidationError
from tests._alembic import run_alembic
from tests._project_scoped_seed import STORY, seed_two_projects
from tests.services.test_relation_service import W

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence
    from pathlib import Path

    from sqlalchemy.engine import Engine

AUTHOR = "human:tester"


@pytest.fixture
def w(engine_with_schema: Engine, tmp_path: Path) -> Iterator[W]:
    with make_session_factory(engine_with_schema)() as session:
        yield W(session, tmp_path)


def _set(w: W, tags: Sequence[str], story: str = "US-064") -> list[str]:
    return story_service.set_tags(w.s, project_id=w.pid, story_id=story, tags=tags, author=AUTHOR)


def _count(w: W, model: type[object]) -> int:
    w.s.flush()
    return w.s.scalar(select(func.count()).select_from(model)) or 0


def test_replaces_set_and_normalises(w: W) -> None:
    assert _set(w, [" Market:RU ", "legal:ip-npd-usn", "market:ru"]) == [
        "legal:ip-npd-usn",
        "market:ru",
    ]
    assert _set(w, ["market:th", "legal:ip-npd-usn"]) == ["legal:ip-npd-usn", "market:th"]
    assert story_service.get_tags(w.s, project_id=w.pid, story_id="US-064") == [
        "legal:ip-npd-usn",
        "market:th",
    ]
    kinds = set(w.s.scalars(select(ActivityEventModel.kind)))
    assert "story.tags_changed" in kinds
    assert _set(w, []) == []
    assert _count(w, StoryTagModel) == 0


@pytest.mark.parametrize("bad", ["", "-ru", "market ru", "рынок", "a" * 65, "market/ru"])
def test_invalid_tag_rejected_and_nothing_written(w: W, bad: str) -> None:
    _set(w, ["market:ru"])
    with pytest.raises(ValidationError, match="неверный тег"):
        _set(w, ["legal:entity", bad])
    assert story_service.get_tags(w.s, project_id=w.pid, story_id="US-064") == ["market:ru"]


def test_same_set_again_writes_nothing(w: W) -> None:
    _set(w, ["market:ru", "legal:entity"])
    before = (_count(w, RevisionModel), _count(w, ActivityEventModel))
    _set(w, ["LEGAL:entity", "market:ru"])
    assert (_count(w, RevisionModel), _count(w, ActivityEventModel)) == before


def test_tag_rows_created_once_per_project(w: W) -> None:
    _set(w, ["market:ru"], story="US-064")
    _set(w, ["market:ru", "legal:entity"], story="US-007")
    assert sorted(w.s.scalars(select(TagModel.name))) == ["legal:entity", "market:ru"]
    assert _count(w, StoryTagModel) == 3


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    run_alembic("upgrade", "head", db_url=db_url)
    eng = make_engine(db_url)
    yield eng
    eng.dispose()


def test_mcp_story_tag_set_and_story_get(monkeypatch: pytest.MonkeyPatch, engine: Engine) -> None:
    from cod_doc.mcp.tools import story_tools

    factory, _pids = seed_two_projects(engine)
    monkeypatch.setattr(story_tools, "session_factory", lambda project: (factory, None))
    mcp = FastMCP("test")
    story_tools.register(mcp)
    tool = {n: t.fn for n, t in mcp._tool_manager._tools.items()}

    out = tool["story_tag_set"](project="alpha", story_id=STORY, tags=["Market:RU"])
    assert out == {"story_id": STORY, "tags": ["market:ru"]}
    assert tool["story_get"](project="alpha", story_id=STORY)["tags"] == ["market:ru"]
    assert tool["story_get"](project="beta", story_id=STORY)["tags"] == []
    with pytest.raises(ValueError, match="неверный тег"):
        tool["story_tag_set"](project="alpha", story_id=STORY, tags=["market ru"])
    with pytest.raises(ValueError, match="US-404"):
        tool["story_tag_set"](project="alpha", story_id="US-404", tags=[])
    with transactional(factory) as session:
        assert session.scalar(select(func.count()).select_from(StoryTagModel)) == 1
