"""COR-004 (RFC 43 §3.3): задачи и вопросы истории в context_get(story)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import (
    Priority,
    QuestionLinkKind,
    QuestionRelation,
    ScenarioKind,
    UserStoryStatus,
    saved_row_id,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    DependencyModel,
    PlanModel,
    PlanSectionModel,
    ProjectModel,
    StoryLinkModel,
    TaskModel,
    UserStoryModel,
)
from cod_doc.services import (
    context_service,
    question_service,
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

#: task_id → (статус, приоритет, тип); порядок объявления намеренно не ответный.
TASKS = {
    "TS-001": ("done", "critical", "feature"),
    "TS-002": ("todo", "low", "test"),
    "TS-003": ("pending", "high", "bug"),
    "TS-004": ("in_progress", "high", "feature"),
    "TS-005": ("cancelled", "high", "chore"),
}
ORDERED = ["TS-003", "TS-004", "TS-002", "TS-001", "TS-005"]


def _relate(session: Session, pid: ProjectId, frm: str, type_: str, to: str) -> None:
    relation_service.relate(
        session, project_id=pid, from_ref=frm, type=type_, to_ref=to, author=AUTHOR
    )


def _question(
    session: Session,
    pid: ProjectId,
    qid: str,
    *edges: tuple[str, str],
    priority: Priority = Priority.MEDIUM,
) -> None:
    question_service.create(
        session,
        project_id=pid,
        title=f"Title {qid}",
        question="?",
        author=AUTHOR,
        priority=priority,
        question_id=qid,
    )
    for type_, to in edges:
        _relate(session, pid, f"question:{qid}", type_, to)


def _resolve(session: Session, pid: ProjectId, qid: str, text: str) -> None:
    question_service.resolve(
        session, project_id=pid, question_id=qid, author=AUTHOR, resolution=text
    )


@pytest.fixture
def seeded(engine_with_schema: Any) -> Iterator[tuple[Session, ProjectId]]:
    """US-001 без связей и пять задач разного статуса и приоритета, TS-900 — чужая."""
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
        for task_id, (status, priority, type_) in {
            **TASKS,
            "TS-900": ("todo", "high", "bug"),
        }.items():
            session.add(
                TaskModel(
                    project_id=pid,
                    task_id=task_id,
                    plan_id=plan.row_id,
                    section_id=sec.row_id,
                    title=f"Task {task_id}",
                    status=status,
                    type=type_,
                    priority=priority,
                )
            )
        session.flush()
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
        yield session, pid


def _implemented(session: Session, pid: ProjectId, *task_ids: str) -> None:
    for task_id in task_ids:
        _relate(session, pid, "story:US-001", "implemented_by", f"task:{task_id}")


def _story(session: Session, pid: ProjectId, **kw: Any) -> dict[str, Any]:
    return as_json(context_service.context_get(session, pid, "story", "US-001", **kw))


def _why(entries: list[dict[str, Any]], key: str) -> dict[str, str]:
    return {e[key]: e["why"] for e in entries}


def test_tasks_carry_status_type_and_stable_order(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _implemented(session, pid, *TASKS)
    tasks = _story(session, pid)["related"]["tasks"]
    assert [t["task_id"] for t in tasks] == ORDERED
    assert tasks[0] == {
        "ref": "task:TS-003",
        "title": "Task TS-003",
        "why": "task:implemented_by",
        "resolved": True,
        "task_id": "TS-003",
        "status": "todo",  # легаси pending сведён к канону
        "type": "bug",
        "priority": "high",
        "blocked_by": [],
    }
    assert all(t["status"] and t["type"] for t in tasks)


def _legacy_link(session: Session, pid: ProjectId, task_id: str) -> None:
    story_row = session.scalar(
        select(UserStoryModel.row_id).where(
            UserStoryModel.project_id == pid, UserStoryModel.story_id == "US-001"
        )
    )
    session.add(
        StoryLinkModel(
            story_id=story_row, to_kind="task", to_ref=task_id, relation="implemented_by"
        )
    )
    session.flush()


def test_legacy_story_links_give_full_task_list(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    for task_id in TASKS:
        _legacy_link(session, pid, task_id)
    _implemented(session, pid, "TS-002")  # то же ребро из графа: повтора нет
    assert [t["task_id"] for t in _story(session, pid)["related"]["tasks"]] == ORDERED


def test_dangling_task_link_keeps_entry_shape(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _implemented(session, pid, "TS-001")
    _legacy_link(session, pid, "TS-777")
    first, last = _story(session, pid)["related"]["tasks"]
    assert last.keys() == first.keys()
    assert (last["task_id"], last["resolved"], last["status"], last["type"]) == (
        "TS-777",
        False,
        None,
        None,
    )


def test_bug_fixing_story_scenario_is_a_story_task(seeded: tuple[Session, ProjectId]) -> None:
    """Ребро ``fixes`` здесь — проектный тип: встроенный заводит COR-015."""
    session, pid = seeded
    for scenario_id in ("SCN-001", "SCN-002"):
        scenario_service.create(
            session,
            project_id=pid,
            scenario_id=scenario_id,
            title=scenario_id,
            kind=ScenarioKind.HAPPY_PATH,
            preconditions="p",
            expected="e",
            steps=["s"],
            group_key="g",
            author=AUTHOR,
        )
    _relate(session, pid, "scenario:SCN-001", "verifies", "criterion:US-001#1")
    relation_service.define_type(
        session,
        project_id=pid,
        spec=relation_service.RelationTypeSpec(
            name="fixes", inverse="fixed_by", from_kinds=["task"], to_kinds=["scenario"]
        ),
        author=AUTHOR,
    )
    _relate(session, pid, "task:TS-003", "fixes", "scenario:SCN-001")
    _relate(session, pid, "task:TS-900", "fixes", "scenario:SCN-002")  # сценарий чужой
    _implemented(session, pid, "TS-002")
    _question(session, pid, "Q-001", ("blocks", "task:TS-003"))
    out = _story(session, pid)["related"]
    assert _why(out["tasks"], "task_id") == {
        "TS-003": "task:fixes",
        "TS-002": "task:implemented_by",
    }
    assert _why(out["questions"], "question_id") == {"Q-001": "question:blocks:task:TS-003"}


def test_task_question_comes_open_and_resolved(seeded: tuple[Session, ProjectId]) -> None:
    """COR-053: решённый вопрос задачи идёт с ответом, после решённых на саму историю."""
    session, pid = seeded
    _implemented(session, pid, "TS-001", "TS-002")
    _question(session, pid, "Q-001", ("about", "task:TS-002"), priority=Priority.CRITICAL)
    _question(session, pid, "Q-002", ("about", "story:US-001"), priority=Priority.LOW)
    _question(session, pid, "Q-003", ("about", "task:TS-900"))
    _question(session, pid, "Q-004", ("blocks", "task:TS-001"))
    _question(session, pid, "Q-005", ("about", "task:TS-002"))
    _question(session, pid, "Q-006", ("addressed_by", "task:TS-002"))
    _resolve(session, pid, "Q-006", "задача заведена по ответу")
    _resolve(session, pid, "Q-001", "ответ задачи")
    _resolve(session, pid, "Q-002", "ответ истории")
    _resolve(session, pid, "Q-003", "чужая задача")
    question_service.drop(
        session, project_id=pid, question_id="Q-005", author=AUTHOR, resolution="не нужен"
    )
    questions = _story(session, pid)["related"]["questions"]
    assert [(q["question_id"], q["why"], q["resolution"]) for q in questions] == [
        ("Q-004", "question:blocks:task:TS-001", None),
        ("Q-002", "question:about:story:US-001", "ответ истории"),
        ("Q-001", "question:about:task:TS-002", "ответ задачи"),
        ("Q-006", "question:addressed_by:task:TS-002", "задача заведена по ответу"),
    ]


def _waits(session: Session, waiting: str, *blockers: str) -> None:
    rows = {t.task_id: t.row_id for t in session.scalars(select(TaskModel))}
    for blocker in blockers:
        session.add(DependencyModel(from_task_id=rows[waiting], to_task_id=rows[blocker]))
    session.flush()


def test_open_task_names_only_open_blockers(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _implemented(session, pid, "TS-001", "TS-002", "TS-004")
    # TS-003 (легаси pending) и TS-900 — не задачи истории: блокеру это не нужно.
    _waits(session, "TS-002", "TS-900", "TS-003", "TS-001", "TS-005")
    _waits(session, "TS-001", "TS-900")  # закрытая задача уже ничего не ждёт
    tasks = {t["task_id"]: t["blocked_by"] for t in _story(session, pid)["related"]["tasks"]}
    assert tasks == {
        "TS-002": [
            {"task_id": "TS-003", "status": "todo"},
            {"task_id": "TS-900", "status": "todo"},
        ],
        "TS-004": [],
        "TS-001": [],
    }


def test_resolved_question_of_story_and_criterion_carries_answer(
    seeded: tuple[Session, ProjectId],
) -> None:
    session, pid = seeded
    _question(session, pid, "Q-001", ("about", "story:US-001"))
    _question(session, pid, "Q-002", ("about", "criterion:US-001#1"))
    _question(session, pid, "Q-003", ("about", "story:US-001"))
    _question(session, pid, "Q-004", ("blocks", "criterion:US-001#0"), priority=Priority.LOW)
    _resolve(session, pid, "Q-001", "Критерий 1 отменён")
    _resolve(session, pid, "Q-002", "д" * 1000)
    question_service.drop(
        session, project_id=pid, question_id="Q-003", author=AUTHOR, resolution="не нужен"
    )
    opened, first, second = _story(session, pid)["related"]["questions"]
    assert (opened["question_id"], opened["status"], opened["resolution"]) == (
        "Q-004",
        "open",
        None,
    )
    assert opened["why"] == "question:blocks:criterion:US-001#0"
    assert first == {
        "ref": "question:Q-001",
        "title": "Title Q-001",
        "why": "question:about:story:US-001",
        "resolved": True,
        "question_id": "Q-001",
        "status": "resolved",
        "priority": "medium",
        "resolution": "Критерий 1 отменён",
        "resolved_by_adr": None,
    }
    assert second["why"] == "question:about:criterion:US-001#1"
    assert second["resolution"] == "д" * 600 + "…"


def test_answer_given_by_option_or_adr_is_visible(seeded: tuple[Session, ProjectId]) -> None:
    """Вопрос можно закрыть без текста: вариантом или решением."""
    session, pid = seeded
    question_service.create(
        session,
        project_id=pid,
        title="Which?",
        question="?",
        author=AUTHOR,
        options=[("SQLite", None), ("Postgres", None)],
        question_id="Q-001",
    )
    _relate(session, pid, "question:Q-001", "about", "story:US-001")
    question = question_service.get(session, pid, "Q-001")
    assert question is not None
    options = question_service.list_options(session, saved_row_id(question))
    question_service.resolve(
        session,
        project_id=pid,
        question_id="Q-001",
        author=AUTHOR,
        chosen_option=options[1].position,
        by_adr="ADR-007",
    )
    (question,) = _story(session, pid)["related"]["questions"]
    assert (question["resolution"], question["resolved_by_adr"]) == ("Postgres", "ADR-007")


def test_question_with_several_edges_is_listed_once(seeded: tuple[Session, ProjectId]) -> None:
    """``why`` — ближняя цель: история раньше задачи, ``blocks`` раньше ``about``."""
    session, pid = seeded
    _implemented(session, pid, "TS-002")
    _question(
        session,
        pid,
        "Q-001",
        ("blocks", "task:TS-002"),
        ("about", "story:US-001"),
        ("blocks", "story:US-001"),
    )
    question_service.link(  # прежняя таблица: то же ребро, что и в графе
        session,
        project_id=pid,
        question_id="Q-001",
        to_kind=QuestionLinkKind.TASK,
        to_ref="TS-002",
        relation=QuestionRelation.BLOCKS,
        author=AUTHOR,
    )
    questions = _story(session, pid)["related"]["questions"]
    assert _why(questions, "question_id") == {"Q-001": "question:blocks:story:US-001"}
    assert len(questions) == 1


def test_urgent_unrelated_question_stays_out(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _implemented(session, pid, "TS-002")
    _question(session, pid, "Q-001", priority=Priority.CRITICAL)
    _question(session, pid, "Q-002", ("blocks", "task:TS-002"), priority=Priority.LOW)
    out = _story(session, pid)
    assert [q["question_id"] for q in out["related"]["questions"]] == ["Q-002"]
    assert out["hints"]["open_questions"] == [
        {
            "question_id": "Q-002",
            "title": "Title Q-002",
            "status": "open",
            "priority": "low",
            "relation": "blocks",
        }
    ]
    # У задачи добор срочными остаётся.
    task = context_service.context_get(session, pid, "task", "TS-002")
    assert [q["question_id"] for q in task["hints"]["open_questions"]] == ["Q-002", "Q-001"]


def test_small_budget_keeps_open_tasks_first(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _implemented(session, pid, *TASKS)
    out = _story(session, pid, token_budget=100)
    kept = [t["task_id"] for t in out["related"]["tasks"]]
    assert out["meta"]["tokens_used"] <= 100
    assert out["meta"]["truncated"] is True
    assert kept
    assert kept == ORDERED[: len(kept)]
    assert len(kept) < len(ORDERED)
