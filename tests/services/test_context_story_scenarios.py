"""COR-003 (RFC 43 §3.3): сценарии истории и её критериев в context_get(story)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import (
    Priority,
    ScenarioKind,
    ScenarioLinkKind,
    ScenarioRelation,
    ScenarioStatus,
    UserStoryStatus,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel, StoryLinkModel, UserStoryModel
from cod_doc.services import (
    context_service,
    relation_service,
    scenario_service,
    story_service,
)
from tests._json import as_json
from tests._roles import role

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:test"


def _scenario(
    session: Session,
    pid: ProjectId,
    scenario_id: str,
    *,
    title: str | None = None,
    kind: ScenarioKind = ScenarioKind.HAPPY_PATH,
    status: ScenarioStatus = ScenarioStatus.DRAFT,
) -> None:
    scenario_service.create(
        session,
        project_id=pid,
        scenario_id=scenario_id,
        title=title or f"Title {scenario_id}",
        kind=kind,
        preconditions="Есть проект",
        expected="Видно результат",
        steps=["Открыть страницу"],
        group_key="g",
        status=status,
        author=AUTHOR,
    )


def _verifies(session: Session, pid: ProjectId, scenario_id: str, to_ref: str) -> None:
    relation_service.relate(
        session,
        project_id=pid,
        from_ref=f"scenario:{scenario_id}",
        type="verifies",
        to_ref=to_ref,
        author=AUTHOR,
    )


@pytest.fixture
def seeded(engine_with_schema: Any) -> Iterator[tuple[Session, int]]:
    """Два критерия; SCN-001/002 — на критерий 1, SCN-003 — на историю."""
    with transactional(make_session_factory(engine_with_schema)) as session:
        proj = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
        session.add(proj)
        session.flush()
        pid = proj.row_id
        story_service.create(
            session,
            project_id=pid,
            story_id="US-001",
            acted_by=role(session, pid, "user"),
            narrative="As a user",
            priority=Priority.MEDIUM,
            status=UserStoryStatus.DRAFT,
            author=AUTHOR,
            acceptance=["first", "second"],
        )
        _scenario(session, pid, "SCN-001", status=ScenarioStatus.CONFIRMED)
        _scenario(session, pid, "SCN-002", kind=ScenarioKind.ERROR_PATH)
        _scenario(session, pid, "SCN-003")
        _verifies(session, pid, "SCN-001", "criterion:US-001#1")
        # Прежняя таблица scenario_link даёт то же ребро, что и relation.
        scenario_service.link(
            session,
            project_id=pid,
            scenario_id="SCN-002",
            to_kind=ScenarioLinkKind.CRITERION,
            to_ref="US-001#1",
            relation=ScenarioRelation.VERIFIES,
            author=AUTHOR,
        )
        _verifies(session, pid, "SCN-003", "story:US-001")
        yield session, pid


def _story(session: Session, pid: ProjectId, **kw: Any) -> dict[str, Any]:
    return as_json(context_service.context_get(session, pid, "story", "US-001", **kw))


def test_scenarios_are_laid_out_by_criterion_and_story(seeded: tuple[Session, ProjectId]) -> None:
    out = _story(*seeded)
    first, second = out["core"]["criteria"]
    assert first["scenarios"] == []
    assert second["scenarios"] == [
        {
            "scenario_id": "SCN-001",
            "title": "Title SCN-001",
            "kind": "happy_path",
            "status": "confirmed",
            "evidence": None,
        },
        {
            "scenario_id": "SCN-002",
            "title": "Title SCN-002",
            "kind": "error_path",
            "status": "draft",
            "evidence": None,
        },
    ]
    assert out["related"]["scenarios"] == [
        {
            "ref": "scenario:SCN-003",
            "title": "Title SCN-003",
            "why": "verified_by",
            "resolved": True,
            "scenario_id": "SCN-003",
            "kind": "happy_path",
            "status": "draft",
            "evidence": None,
        }
    ]


def test_retired_scenarios_are_absent(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    for scenario_id in ("SCN-001", "SCN-003"):
        scenario_service.retire(session, project_id=pid, scenario_id=scenario_id, author=AUTHOR)
    out = _story(session, pid)
    assert [s["scenario_id"] for s in out["core"]["criteria"][1]["scenarios"]] == ["SCN-002"]
    assert out["related"]["scenarios"] == []


def test_other_edges_of_criterion_are_not_scenarios(seeded: tuple[Session, ProjectId]) -> None:
    """В критерий идут только сценарии с ребром verifies."""
    session, pid = seeded
    _scenario(session, pid, "SCN-004")
    relation_service.relate(
        session,
        project_id=pid,
        from_ref="scenario:SCN-004",
        type="relates_to",
        to_ref="criterion:US-001#0",
        author=AUTHOR,
    )
    assert _story(session, pid)["core"]["criteria"][0]["scenarios"] == []


def test_small_budget_keeps_criteria_and_drops_scenarios(seeded: tuple[Session, ProjectId]) -> None:
    """Текст критериев важнее сценариев: сначала он, сценарии — на остаток."""
    session, pid = seeded
    for n in range(10, 20):
        _scenario(session, pid, f"SCN-0{n}", title="Длинный заголовок " * 10)
        _verifies(session, pid, f"SCN-0{n}", "criterion:US-001#0")
    budget = 200
    out = _story(session, pid, token_budget=budget)
    assert out["meta"]["tokens_used"] <= budget
    assert out["meta"]["truncated"] is True
    assert [c["text"] for c in out["core"]["criteria"]] == ["first", "second"]
    assert 0 < len(out["core"]["criteria"][0]["scenarios"]) < 10


def test_dangling_scenario_ref_keeps_entry_shape(seeded: tuple[Session, ProjectId]) -> None:
    """Ссылка на несуществующий сценарий видна, поля карточки есть и пусты."""
    session, pid = seeded
    row_id = session.scalar(select(UserStoryModel.row_id).where(UserStoryModel.project_id == pid))
    session.add(
        StoryLinkModel(story_id=row_id, to_kind="scenario", to_ref="SCN-999", relation="relates_to")
    )
    session.flush()
    live, dangling = sorted(
        _story(session, pid)["related"]["scenarios"], key=lambda e: e["scenario_id"]
    )
    assert dangling.keys() == live.keys()
    assert (dangling["scenario_id"], dangling["resolved"]) == ("SCN-999", False)
    assert (dangling["kind"], dangling["status"], dangling["evidence"]) == (None, None, None)
