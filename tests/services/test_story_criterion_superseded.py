"""DEBT-022: снятый (superseded) критерий не держит историю вне ``ready_for_review``.

Факт из orakul (2026-11-22): при решении «критерий заменён / перенесён» в 11
историй добавили критерии-примечания; старые критерии и сами примечания с
``met=false`` оставались в знаменателе покрытия, и истории не могли стать
``ready_for_review``. Снятый критерий остаётся в истории как след решения, но в
покрытие не входит, а ``story_get`` показывает, чем он заменён.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from mcp.server.fastmcp import FastMCP

from cod_doc.domain.entities import (
    EntityKind,
    Priority,
    StoryLinkKind,
    StoryRelation,
    TaskType,
    UserStoryStatus,
)
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.services import revision_service as rev
from cod_doc.services import story_service as stories
from cod_doc.services import task_service as tasks
from tests._alembic import run_alembic
from tests._project_scoped_seed import STORY, seed_two_projects
from tests._roles import role
from tests._story_seed import seed_plan_with_section, seed_project

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:test"


def _story(session: Session, pid: ProjectId, story_id: str, acceptance: list[str]) -> int:
    s = stories.create(
        session,
        project_id=pid,
        story_id=story_id,
        acted_by=role(session, pid, "Owner"),
        narrative="As X, I want Y, so Z.",
        priority=Priority.MEDIUM,
        status=UserStoryStatus.READY,
        author=AUTHOR,
        acceptance=acceptance,
    )
    assert s.row_id is not None
    return s.row_id


def _supersede(session: Session, pid: ProjectId, position: int, by: str | None) -> Any:
    return stories.set_criterion_superseded(
        session,
        project_id=pid,
        story_id="US-001",
        position=position,
        superseded_by=by,
        author=AUTHOR,
    )


def test_superseded_criterion_leaves_denominator_and_unblocks_review(
    engine_with_schema: Engine,
) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        pid = seed_project(session)
        plan_id, sec_id = seed_plan_with_section(session, pid)
        tasks.create(
            session,
            project_id=pid,
            plan_id=plan_id,
            section_id=sec_id,
            task_id="TST-001",
            title="t",
            type=TaskType.FEATURE,
            priority=Priority.LOW,
            author=AUTHOR,
        )
        _story(session, pid, "US-001", ["Действующий.", "Перенесён в US-002."])
        _story(session, pid, "US-002", ["Новый дом критерия."])
        stories.link(
            session,
            project_id=pid,
            story_id="US-001",
            to_kind=StoryLinkKind.TASK,
            to_ref="TST-001",
            relation=StoryRelation.IMPLEMENTED_BY,
            author=AUTHOR,
        )
        tasks.complete(session, task_id="TST-001", author=AUTHOR, project_id=pid)
        stories.set_criterion_met(
            session, project_id=pid, story_id="US-001", position=0, met=True, author=AUTHOR
        )
        before = stories.coverage(session, "US-001", project_id=pid)
        assert before.status is stories.CoverageStatus.IN_PROGRESS

        ac = _supersede(session, pid, 1, "US-002")
        assert (ac.superseded_by, ac.met) == ("US-002", False)

        cov = stories.coverage(session, "US-001", project_id=pid)
        assert cov.status is stories.CoverageStatus.READY_FOR_REVIEW
        assert (cov.acceptance_total, cov.acceptance_met, cov.acceptance_superseded) == (1, 1, 1)

        # Возврат в силу — критерий снова держит историю.
        _supersede(session, pid, 1, None)
        cov = stories.coverage(session, "US-001", project_id=pid)
        assert cov.status is stories.CoverageStatus.IN_PROGRESS
        assert (cov.acceptance_total, cov.acceptance_superseded) == (2, 0)


def test_supersede_by_criterion_is_normalised_recorded_and_idempotent(
    engine_with_schema: Engine,
) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        pid = seed_project(session)
        row_id = _story(session, pid, "US-001", ["Старый.", "Новый."])

        ac = _supersede(session, pid, 0, " US-001#1 ")
        assert ac.superseded_by == "US-001#1"
        items = stories.list_acceptance(session, "US-001", project_id=pid)
        assert [(a.position, a.superseded_by) for a in items] == [(0, "US-001#1"), (1, None)]

        history = rev.list_for_entity(session, EntityKind.STORY, row_id, project_id=pid)
        diffs = [json.loads(r.diff) for r in history]
        assert {"op": "criterion_superseded", "position": 0, "old": None, "new": "US-001#1"} in (
            diffs
        )

        _supersede(session, pid, 0, "US-001#1")
        again = rev.list_for_entity(session, EntityKind.STORY, row_id, project_id=pid)
        assert [r.revision_id for r in again] == [r.revision_id for r in history]


@pytest.mark.parametrize(
    ("by", "error"),
    [
        ("US-404", stories.StoryNotFoundError),
        ("US-001", ValueError),  # своя же история — выход из покрытия без замены
        ("US-001#9", stories.AcceptanceNotFoundError),
        ("US-001#0", ValueError),  # сам себя
        ("US-001#x", ValueError),
        ("US-001#²", ValueError),  # isdigit() его пропустил бы, int() — нет
        ("#1", ValueError),
    ],
)
def test_supersede_rejects_dangling_or_malformed_reference(
    engine_with_schema: Engine, by: str, error: type[Exception]
) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        pid = seed_project(session)
        _story(session, pid, "US-001", ["A.", "B."])
        with pytest.raises(error):
            _supersede(session, pid, 0, by)
        assert stories.list_acceptance(session, "US-001", project_id=pid)[0].superseded_by is None


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    db_url = f"sqlite:///{tmp_path / 'test.db'}"
    run_alembic("upgrade", "head", db_url=db_url)
    eng = make_engine(db_url)
    yield eng
    eng.dispose()


def test_mcp_story_get_shows_replacement_and_rejects_other_project(
    monkeypatch: pytest.MonkeyPatch, engine: Engine
) -> None:
    from cod_doc.mcp.tools import story_tools

    factory, pids = seed_two_projects(engine)
    with transactional(factory) as session:
        stories.add_criterion(
            session, project_id=pids["alpha"], story_id=STORY, criterion="A.", author=AUTHOR
        )
        stories.add_criterion(
            session, project_id=pids["beta"], story_id=STORY, criterion="B.", author=AUTHOR
        )
        _story(session, pids["alpha"], "US-002", [])

    monkeypatch.setattr(story_tools, "session_factory", lambda project: (factory, None))
    mcp = FastMCP("test")
    story_tools.register(mcp)
    tool = {n: t.fn for n, t in mcp._tool_manager._tools.items()}

    out = tool["story_supersede_criterion"](
        project="alpha", story_id=STORY, position=0, superseded_by="US-002"
    )
    assert out["superseded_by"] == "US-002"
    got = tool["story_get"](project="alpha", story_id=STORY)
    assert got["acceptance"] == [
        {"position": 0, "criterion": "A.", "met": False, "superseded_by": "US-002"}
    ]
    assert tool["story_coverage"](project="alpha", story_id=STORY)["acceptance_superseded"] == 1

    # US-002 есть только в alpha: из beta на неё сослаться нельзя.
    with pytest.raises(ValueError, match="US-002"):
        tool["story_supersede_criterion"](
            project="beta", story_id=STORY, position=0, superseded_by="US-002"
        )
    beta = tool["story_get"](project="beta", story_id=STORY)
    assert beta["acceptance"][0]["superseded_by"] is None


def test_target_must_be_in_force_so_no_cycle_empties_coverage(
    engine_with_schema: Engine,
) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        pid = seed_project(session)
        _story(session, pid, "US-001", ["A.", "B.", "C."])
        _supersede(session, pid, 0, "US-001#1")
        with pytest.raises(ValueError, match="itself superseded"):
            _supersede(session, pid, 1, "US-001#0")
        # Цепочка к действующему — можно: 0 → 1 → 2.
        _supersede(session, pid, 1, "US-001#2")
        cov = stories.coverage(session, "US-001", project_id=pid)
        assert (cov.acceptance_total, cov.acceptance_superseded) == (1, 2)


def test_remove_refuses_criterion_that_replaces_others(engine_with_schema: Engine) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        pid = seed_project(session)
        _story(session, pid, "US-001", ["Старый.", "Новый."])
        _supersede(session, pid, 0, "US-001#1")
        with pytest.raises(ValueError, match="US-001#0"):
            stories.remove_criterion(
                session, project_id=pid, story_id="US-001", position=1, author=AUTHOR
            )
        assert len(stories.list_acceptance(session, "US-001", project_id=pid)) == 2

        _supersede(session, pid, 0, None)
        stories.remove_criterion(
            session, project_id=pid, story_id="US-001", position=1, author=AUTHOR
        )
        assert [a.position for a in stories.list_acceptance(session, "US-001", project_id=pid)] == [
            0
        ]
