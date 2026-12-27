"""COR-045: пакет не обрывает связи молча — либо все, либо общее число и ``truncated``."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import DocumentStatus, DocumentType, Priority, UserStoryStatus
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
TOTAL = 25
#: Открытые — последние по номеру: порядок рёбер поставил бы их в хвост.
OPEN = ["TS-024", "TS-025"]
TARGETS = [("story", "US-001"), ("question", "Q-001"), ("adr", "ADR-001")]


@pytest.fixture
def seeded(engine_with_schema: Any) -> Iterator[tuple[Session, int]]:
    """По 25 задач у истории, вопроса и ADR; у вопроса ещё один документ."""
    with transactional(make_session_factory(engine_with_schema)) as session:
        now = datetime.now(UTC)
        proj = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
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
        task_ids = [f"TS-{n:03}" for n in range(1, TOTAL + 1)]
        for task_id in task_ids:
            session.add(
                TaskModel(
                    project_id=pid,
                    task_id=task_id,
                    plan_id=plan.row_id,
                    section_id=sec.row_id,
                    title=f"Task {task_id}",
                    status="todo" if task_id in OPEN else "done",
                    type="feature",
                    priority="low" if task_id in OPEN else "critical",
                )
            )
        session.flush()
        story_service.create(
            session,
            project_id=pid,
            story_id="US-001",
            acted_by=role(session, pid, "user"),
            narrative="n",
            priority=Priority.MEDIUM,
            status=UserStoryStatus.DRAFT,
            author=AUTHOR,
        )
        question_service.create(
            session, project_id=pid, title="Q", question="?", author=AUTHOR, question_id="Q-001"
        )
        adr_service.create(
            session,
            project_id=pid,
            title="A",
            adr_id="ADR-001",
            context="c",
            decision="d",
            alternatives="a",
            consequences="k",
            author=AUTHOR,
        )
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
        edges = [
            (source, type_, f"task:{task_id}")
            for source, type_ in (
                ("story:US-001", "implemented_by"),
                ("question:Q-001", "blocks"),
                ("adr:ADR-001", "implemented_by"),
            )
            for task_id in task_ids
        ]
        for source, type_, target in [*edges, ("question:Q-001", "about", "document:d/one")]:
            relation_service.relate(
                session,
                project_id=pid,
                from_ref=source,
                type=type_,
                to_ref=target,
                author=AUTHOR,
            )
        yield session, pid


@pytest.mark.parametrize(("kind", "key"), TARGETS)
def test_all_relations_fit_default_budget(
    seeded: tuple[Session, ProjectId], kind: str, key: str
) -> None:
    session, pid = seeded
    out = as_json(context_service.context_get(session, pid, kind, key))
    tasks = out["related"]["tasks"]
    assert len(tasks) == TOTAL
    assert [t["task_id"] for t in tasks[:2]] == OPEN
    assert all(t["status"] and t["type"] for t in tasks)
    assert out["meta"]["truncated"] is False
    assert out["meta"]["related_total"] == {}


@pytest.mark.parametrize(("kind", "key"), TARGETS)
def test_cut_slot_reports_total_and_keeps_open_tasks(
    seeded: tuple[Session, ProjectId], kind: str, key: str
) -> None:
    session, pid = seeded
    budget = 200
    out = as_json(context_service.context_get(session, pid, kind, key, token_budget=budget))
    tasks = out["related"]["tasks"]
    assert len(OPEN) <= len(tasks) < TOTAL
    assert [t["task_id"] for t in tasks[:2]] == OPEN
    assert out["meta"]["related_total"] == {"tasks": TOTAL}
    assert out["meta"]["truncated"] is True
    assert out["meta"]["tokens_used"] <= budget


@pytest.mark.parametrize(
    ("kind", "key", "slot", "ref"),
    [
        ("question", "Q-001", "documents", "document:d/one"),
        ("story", "US-001", "questions", "question:Q-001"),
    ],
)
def test_long_task_list_does_not_push_out_other_slots(
    seeded: tuple[Session, ProjectId], kind: str, key: str, slot: str, ref: str
) -> None:
    session, pid = seeded
    out = context_service.context_get(session, pid, kind, key, token_budget=200)
    assert [e["ref"] for e in as_json(out["related"])[slot]] == [ref]
