"""ASI-009 (RFC 37 §11.2): context_get для целей question, adr и story."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import (
    DocumentStatus,
    DocumentType,
    Priority,
    TaskType,
)
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import PlanModel, PlanSectionModel, ProjectModel, TaskModel
from cod_doc.services import (
    adr_service,
    context_service,
    doc_service,
    question_service,
    relation_service,
    story_service,
)
from tests._json import as_json
from tests._roles import role

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:test"
LONG = "слово " * 400


def _relate(session: Session, pid: ProjectId, frm: str, type_: str, to: str) -> None:
    relation_service.relate(
        session, project_id=pid, from_ref=frm, type=type_, to_ref=to, author=AUTHOR
    )


def _task(session: Session, pid: ProjectId, plan_id: int, sec_id: int, task_id: str) -> None:
    session.add(
        TaskModel(
            project_id=pid,
            task_id=task_id,
            plan_id=plan_id,
            section_id=sec_id,
            title=f"Task {task_id}",
            status="todo",
            type=TaskType.FEATURE.value,
            priority=Priority.MEDIUM.value,
        )
    )
    session.flush()


@pytest.fixture
def seeded(engine_with_schema: Any) -> Iterator[tuple[Session, ProjectId]]:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
        proj.created = now
        proj.updated = now
        session.add(proj)
        session.flush()
        pid = proj.row_id
        plan = PlanModel(project_id=pid, scope="p-plan", created=now, last_updated=now)
        session.add(plan)
        session.flush()
        sec = PlanSectionModel(
            plan_id=plan.row_id, letter="A", title="Core", slug="A-Core", position=0
        )
        session.add(sec)
        session.flush()
        for tid in ("T-001", "T-002"):
            _task(session, pid, plan.row_id, sec.row_id, tid)
        doc_service.create(
            session,
            project_id=pid,
            doc_key="d/one",
            type=DocumentType.MODULE_SPEC,
            status=DocumentStatus.ACTIVE,
            title="Doc one",
            author=AUTHOR,
            owner=AUTHOR,
            path="docs/d/one.md",
            reindex=False,
        )
        question_service.create(
            session,
            project_id=pid,
            title="Which store?",
            question=LONG,
            context=LONG,
            author=AUTHOR,
            options=[("SQLite", LONG), ("Postgres", "heavy")],
            question_id="Q-001",
        )
        _relate(session, pid, "question:Q-001", "about", "document:d/one")
        _relate(session, pid, "question:Q-001", "blocks", "task:T-001")

        for aid in ("ADR-001", "ADR-002", "ADR-003"):
            adr_service.create(
                session,
                project_id=pid,
                title=f"Decision {aid}",
                adr_id=aid,
                context="ctx " + LONG,
                decision="dec",
                alternatives="alt",
                consequences="cons",
                author=AUTHOR,
            )
        adr_service.relate(
            session, project_id=pid, from_adr_id="ADR-001", to_adr_id="ADR-002", kind="depends_on"
        )
        adr_service.supersede(
            session, project_id=pid, superseding_adr_id="ADR-003", superseded_adr_id="ADR-001"
        )
        adr_service.link_task(session, project_id=pid, adr_id="ADR-001", task_id="T-002")

        from cod_doc.domain.entities import UserStoryStatus

        story_service.create(
            session,
            project_id=pid,
            story_id="US-001",
            acted_by=role(session, pid, "user"),
            narrative="As a user " + LONG,
            priority=Priority.MEDIUM,
            status=UserStoryStatus.DRAFT,
            author=AUTHOR,
            acceptance=["first", "second"],
        )
        story_service.set_criterion_met(
            session, project_id=pid, story_id="US-001", position=1, met=True, author=AUTHOR
        )
        _relate(session, pid, "story:US-001", "implemented_by", "task:T-001")
        _relate(session, pid, "story:US-001", "specified_in", "document:d/one")
        yield session, pid


def _refs(entries: list[dict[str, Any]]) -> dict[str, str]:
    return {e["ref"]: e["why"] for e in entries}


def test_question_l1_has_options_and_relations(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    out = as_json(context_service.context_get(session, pid, "question", "Q-001"))
    core = out["core"]
    assert {"question", "context", "options"} <= core.keys()
    assert [o["label"] for o in core["options"]] == ["SQLite", "Postgres"]
    assert all("body" in o for o in core["options"])
    assert _refs(out["related"]["documents"]) == {"document:d/one": "about"}
    assert _refs(out["related"]["tasks"]) == {"task:T-001": "blocks"}


def test_story_gives_its_own_and_criteria_designs(seeded: tuple[Session, ProjectId]) -> None:
    """COR-009: макет истории раньше макетов критериев, ``note`` видна."""
    session, pid = seeded
    _relate(session, pid, "criterion:US-001#1", "designed_in", "design:design/x.pen#n2")
    relation_service.relate(
        session,
        project_id=pid,
        from_ref="story:US-001",
        type="designed_in",
        to_ref="design:design/x.pen#n1",
        note="Пустая корзина",
        author=AUTHOR,
    )
    out = context_service.context_get(session, pid, "story", "US-001")
    assert out["related"]["design"] == [
        {
            "ref": "design:design/x.pen#n1",
            "title": None,
            "why": "design:designed_in",
            "resolved": True,
            "note": "Пустая корзина",
        },
        {
            "ref": "design:design/x.pen#n2",
            "title": None,
            "why": "design:designed_in:criterion:US-001#1",
            "resolved": True,
            "note": None,
        },
    ]
    assert [c["scenarios"] for c in out["core"]["criteria"]] == [[], []]


def test_design_edges_have_their_own_slot(seeded: tuple[Session, ProjectId]) -> None:
    """COR-008: своё место есть и у проектного типа, и у ``about`` вопроса."""
    session, pid = seeded
    relation_service.define_type(
        session,
        project_id=pid,
        spec=relation_service.RelationTypeSpec(
            name="drawn_in", inverse="draws", from_kinds=["story"], to_kinds=["design"]
        ),
        author=AUTHOR,
    )
    _relate(session, pid, "story:US-001", "drawn_in", "design:design/x.pen#n1")
    _relate(session, pid, "question:Q-001", "about", "design:design/x.pen#n1")
    _relate(session, pid, "question:Q-001", "about", "code:a.py::f")
    story = as_json(context_service.context_get(session, pid, "story", "US-001"))["related"]
    assert _refs(story["design"]) == {"design:design/x.pen#n1": "design:drawn_in"}
    assert story["code"] == []
    question = as_json(context_service.context_get(session, pid, "question", "Q-001"))["related"]
    assert _refs(question["design"]) == {"design:design/x.pen#n1": "about"}
    assert _refs(question["code"]) == {"code:a.py::f": "about"}


def test_adr_l1_has_body_and_graph_neighbours(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    out = as_json(context_service.context_get(session, pid, "adr", "ADR-001"))
    assert {"context", "decision", "alternatives", "consequences"} <= out["core"].keys()
    assert set(_refs(out["related"]["adrs"])) == {"adr:ADR-002", "adr:ADR-003"}
    assert set(_refs(out["related"]["tasks"])) == {"task:T-002"}


def test_story_l1_has_criteria_and_links(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    out = as_json(context_service.context_get(session, pid, "story", "US-001"))
    assert out["core"]["criteria"] == [
        {"position": 0, "text": "first", "met": False, "scenarios": []},
        {"position": 1, "text": "second", "met": True, "scenarios": []},
    ]
    assert set(_refs(out["related"]["tasks"])) == {"task:T-001"}
    assert set(_refs(out["related"]["documents"])) == {"document:d/one"}
    assert out["related"]["scenarios"] == []


@pytest.mark.parametrize(
    ("kind", "tid"), [("question", "Q-001"), ("adr", "ADR-001"), ("story", "US-001")]
)
def test_budget_respected_for_new_targets(
    seeded: tuple[Session, ProjectId], kind: str, tid: str
) -> None:
    session, pid = seeded
    out = context_service.context_get(session, pid, kind, tid, token_budget=200)
    assert out["meta"]["tokens_used"] <= 200
    assert out["meta"]["truncated"] is True


@pytest.mark.parametrize(
    ("kind", "tid"), [("question", "Q-001"), ("adr", "ADR-001"), ("story", "US-001")]
)
def test_l0_returns_only_summary(seeded: tuple[Session, ProjectId], kind: str, tid: str) -> None:
    session, pid = seeded
    out = context_service.context_get(session, pid, kind, tid, depth="L0")
    assert out["core"] == {}
    assert not any(out["related"].values())


def test_l2_degrades_to_l1(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    out = context_service.context_get(session, pid, "question", "Q-001", depth="L2")
    assert out["meta"]["effective_depth"] == "L1"


def test_unknown_target_lists_all_kinds(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    with pytest.raises(ValueError, match="document, task, plan, module, question, adr, story"):
        context_service.context_get(session, pid, "alien", "x")
    with pytest.raises(ValueError, match=r"Question not found: 'Q-999'"):
        context_service.context_get(session, pid, "question", "Q-999")
