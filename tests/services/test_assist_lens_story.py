"""ASI-069: линза ``story`` — критерии, покрытие, задачи по истории (RFC 37 §3.3, §14, §20.3)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select

from cod_doc.config import Config
from cod_doc.domain.entities import (
    AssistMode,
    Priority,
    ScenarioKind,
    ScenarioLinkKind,
    ScenarioRelation,
    ScenarioRunVerdict,
    StoryLinkKind,
    StoryRelation,
    TaskType,
    UserStoryStatus,
)
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import AssistPolicyModel, ProjectModel, TaskModel
from cod_doc.services import (
    approval_service,
    llm_privacy,
    plan_service,
    scenario_run_service,
    scenario_service,
    story_service,
    story_verification_service,
    task_service,
)
from cod_doc.services.assist_service import TargetRef, TurnResult, lenses, turn
from cod_doc.services.assist_service import gaps as gap_card
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service.policy import Caller
from tests._json import as_json
from tests._roles import role
from tests._scripted_adapter import ScriptedAdapter, json_action

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
WRITER = Caller(AUTHOR, "writer", frozenset({"alice"}))
POLICY = llm_privacy.load_policy(None)
US1 = TargetRef("story", "US-001")


def _story(s: Session, pid: ProjectId, sid: str, status: UserStoryStatus, *criteria: str) -> None:
    story_service.create(
        s, project_id=pid, story_id=sid, acted_by=role(s, pid, "покупатель"), narrative=f"Хочу оплатить {sid}",
        priority=Priority.MEDIUM, author=AUTHOR, status=status, acceptance=list(criteria),
    )  # fmt: skip


def _scenario(s: Session, pid: ProjectId, to_kind: ScenarioLinkKind, to_ref: str) -> str:
    sc = scenario_service.create(
        s, project_id=pid, title=f"Сценарий {to_ref}", kind=ScenarioKind.HAPPY_PATH,
        preconditions="корзина", expected="оплачено", steps=["оплатить"], group_key="pay",
        author=AUTHOR,
    )  # fmt: skip
    scenario_service.link(
        s, project_id=pid, scenario_id=sc.scenario_id, to_kind=to_kind, to_ref=to_ref,
        relation=ScenarioRelation.VERIFIES, author=AUTHOR,
    )  # fmt: skip
    return sc.scenario_id


def _pass_scenarios(s: Session, pid: ProjectId, sid: str) -> None:
    """Приёмка требует подтверждённых и пройденных сценариев (COR-047)."""
    scenario_run_service.start(s, project_id=pid, story_id=sid, app_version="1", author=AUTHOR)
    for check in story_verification_service.get(s, project_id=pid, story_id=sid).scenarios:
        scenario_service.confirm(s, project_id=pid, scenario_id=check.scenario_id, author=AUTHOR)
        scenario_run_service.record(
            s, project_id=pid, story_id=sid, scenario_id=check.scenario_id,
            verdict=ScenarioRunVerdict.PASSED, author=AUTHOR,
        )  # fmt: skip


@pytest.fixture
def factory(engine_with_schema: Any) -> sessionmaker[Session]:
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Any) -> int:
    """US-001 готова к работе: два критерия (первый выполнен, у второго нет сценария), задача TSK-001."""
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        pid = p.row_id
        s.add(AssistPolicyModel(project_id=pid, access_level="draft", changed_by="x"))
        plan = plan_service.create_plan(
            s, project_id=pid, scope="pl", principle=None, author=AUTHOR
        )
        sec = plan_service.create_section(
            s, project_id=pid, plan_scope="pl", letter="A", title="Оплата", author=AUTHOR
        )
        assert plan.row_id is not None and sec.row_id is not None
        task_service.create(
            s, project_id=pid, plan_id=plan.row_id, section_id=sec.row_id, task_id="TSK-001",
            title="Форма оплаты", type=TaskType.FEATURE, priority=Priority.MEDIUM, author=AUTHOR,
        )  # fmt: skip
        _story(s, pid, "US-001", UserStoryStatus.READY, "Карта принимается", "Чек приходит")
        story_service.set_criterion_met(
            s, project_id=pid, story_id="US-001", position=0, met=True, author=AUTHOR
        )
        story_service.link(
            s, project_id=pid, story_id="US-001", to_kind=StoryLinkKind.TASK, to_ref="TSK-001",
            relation=StoryRelation.IMPLEMENTED_BY, author=AUTHOR,
        )  # fmt: skip
        _scenario(s, pid, ScenarioLinkKind.CRITERION, "US-001#0")
        _scenario(s, pid, ScenarioLinkKind.STORY, "US-001")
        return pid


@pytest.fixture
def s(factory: sessionmaker[Session], pid: ProjectId) -> Iterator[Session]:
    with transactional(factory) as session:
        yield session


def _packet(
    s: Session, pid: ProjectId, target: TargetRef = US1, budget: int = 50_000
) -> lc.PacketResult:
    lens, info = lenses.resolve_target(s, pid, target)
    return lc.build(
        s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(budget)
    )


def test_context_packet(s: Session, pid: ProjectId) -> None:
    lens, info = lenses.resolve_target(s, pid, US1)
    assert (lens.name, info.ref, info.graph_ref, info.state) == (
        "story", "US-001", "story:US-001", "ready",
    )  # fmt: skip
    packet = _packet(s, pid)
    items = {i.ref: i for i in packet.items}
    target = items["story:US-001"]
    assert "Хочу оплатить US-001" in target.body
    assert "Карта принимается" in target.body and "met: True" in target.body
    cov = items["coverage:story:US-001"].body
    assert "задачи: всего 1, сделано 0" in cov
    assert "критерии: всего 2, выполнено 1" in cov
    assert "- [x] #0 Карта принимается" in cov and "- [ ] #1 Чек приходит" in cov
    assert "TSK-001 [todo] Форма оплаты" in cov
    assert "SCN-001" in cov and "SCN-002" in cov
    assert "план для новых задач: pl, секция A" in cov
    for budget in (300, 1000):
        small = _packet(s, pid, budget=budget)
        assert sum(i.tokens for i in small.items) <= budget
        assert small.items[0].ref == "story:US-001"

    # без задач — список планов проекта
    _story(s, pid, "US-002", UserStoryStatus.DRAFT)
    other = {i.ref: i for i in _packet(s, pid, TargetRef("story", "US-002")).items}
    assert "планы проекта: pl" in other["coverage:story:US-002"].body


def _rules(s: Session, pid: ProjectId, sid: str) -> dict[str, str]:
    return {g.rule: g.text for g in gap_card(s, pid, TargetRef("story", sid)).gaps}


def test_gaps(s: Session, pid: ProjectId) -> None:
    got = _rules(s, pid, "US-001")
    assert set(got) == {"story.criterion_without_scenario", "story.coverage_incomplete"}
    assert got["story.criterion_without_scenario"] == "Критерии без сценария: 1 — #1."

    _story(s, pid, "US-002", UserStoryStatus.DRAFT)
    assert set(_rules(s, pid, "US-002")) == {"story.no_criteria"}  # draft: покрытие не судим
    _story(s, pid, "US-003", UserStoryStatus.READY, "Один")
    _scenario(s, pid, ScenarioLinkKind.CRITERION, "US-003#0")
    assert set(_rules(s, pid, "US-003")) == {"story.coverage_incomplete"}  # нет задач

    # delivered с полным покрытием — пусто
    _scenario(s, pid, ScenarioLinkKind.CRITERION, "US-001#1")
    story_service.set_criterion_met(
        s, project_id=pid, story_id="US-001", position=1, met=True, author=AUTHOR
    )
    task_service.complete(s, project_id=pid, task_id="TSK-001", author=AUTHOR)
    _pass_scenarios(s, pid, "US-001")
    for step in (
        UserStoryStatus.IN_REVIEW,  # в работу историю перевёл complete
        UserStoryStatus.ACCEPTED,
        UserStoryStatus.DELIVERED,
    ):
        story_service.update_status(
            s, project_id=pid, story_id="US-001", new_status=step, author=AUTHOR
        )
    assert _rules(s, pid, "US-001") == {}


def test_generate_ops() -> None:
    lens = lenses.LENSES["story"]
    assert lens.ops["generate"] == (
        "story_add_criterion", "scenario_create", "task_create", "question_create",
    )  # fmt: skip
    assert {a.op for a in lens.actions} == {"story_add_criterion", "task_create"}


def _draft(title: str) -> dict[str, Any]:
    return {"plan_scope": "pl", "section_letter": "A", "title": title, "type": "feature",
            "priority": "medium", "acceptance": "- [ ] test_pay"}  # fmt: skip


async def test_generate_creates_task_create_proposals(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    propose = {
        "action": "propose",
        "proposals": [
            {"op": "task_create", "args": _draft(t), "rationale": "Часть истории", "basis": ["E1"]}
            for t in ("Implement: приём карты", "Implement: отправка чека")
        ],
        "answer": [{"text": "Две задачи.", "cites": []}],
    }
    adapter = ScriptedAdapter([json_action({"action": "ready"}), json_action(propose)])
    with transactional(factory, commit=False) as s:
        before = s.scalar(select(func.count()).select_from(TaskModel))
    res = await turn(
        factory, pid, adapter=adapter, caller=WRITER,
        cfg=Config(api_key="k", model="main-m", lite_model="lite-m"), target=US1,
        mode=AssistMode.GENERATE, text="Задачи по истории",
    )  # fmt: skip
    assert isinstance(res, TurnResult)
    with transactional(factory, commit=False) as s:
        items = as_json(approval_service.list_approvals(s, pid))["items"]
        assert len(items) == 2
        assert {a["payload"]["args"]["story_id"] for a in items} == {"US-001"}
        assert s.scalar(select(func.count()).select_from(TaskModel)) == before
