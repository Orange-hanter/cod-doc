"""ASI-066: линза ``task`` — пакет контекста, пробелы, операции generate (RFC 37 §3.3, §14)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.config import Config
from cod_doc.domain.entities import (
    AssistMode,
    Priority,
    QuestionLinkKind,
    QuestionRelation,
    TaskStatus,
    TaskType,
)
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import AssistPolicyModel, AssistTurnModel, ProjectModel
from cod_doc.services import (
    approval_service,
    llm_privacy,
    plan_service,
    question_service,
    task_doc_service,
    task_service,
)
from cod_doc.services.assist_service import TargetRef, TurnResult, lenses, turn
from cod_doc.services.assist_service import gaps as gap_card
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service.policy import Caller
from tests._scripted_adapter import ScriptedAdapter, json_action

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
WRITER = Caller(AUTHOR, "writer", frozenset({"alice"}))
POLICY = llm_privacy.load_policy(None)
CHECKLIST = "- [ ] test_checkout проходит\n- [ ] ответ 200"
T1 = TargetRef("task", "TSK-001")
READY = {"action": "ready"}
ANSWER = {"action": "answer", "blocks": [{"text": "Ок.", "cites": []}]}


def _task(s: Session, pid: ProjectId, plan_id: int, sec: int, tid: str, **kw: Any) -> None:
    task_service.create(
        s, project_id=pid, plan_id=plan_id, section_id=sec, task_id=tid, title=f"Задача {tid}",
        type=TaskType.FEATURE, priority=Priority.MEDIUM, author=AUTHOR, **kw,
    )  # fmt: skip


def _question(s: Session, pid: ProjectId, qid: str, task_id: str) -> None:
    question_service.create(
        s, project_id=pid, title=f"Вопрос {qid}", question="?", author=AUTHOR, question_id=qid
    )
    question_service.link(
        s, project_id=pid, question_id=qid, to_kind=QuestionLinkKind.TASK, to_ref=task_id,
        relation=QuestionRelation.ABOUT, author=AUTHOR,
    )  # fmt: skip


@pytest.fixture
def factory(engine_with_schema: Any) -> sessionmaker[Session]:
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Any) -> int:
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
            s, project_id=pid, plan_scope="pl", letter="A", title="Ядро", author=AUTHOR
        )
        assert plan.row_id is not None and sec.row_id is not None
        _task(s, pid, plan.row_id, sec.row_id, "TSK-002", acceptance=CHECKLIST)
        _task(
            s, pid, plan.row_id, sec.row_id, "TSK-001", description="Описание задачи один.",
            acceptance=CHECKLIST, blocked_by=["TSK-002"],
        )  # fmt: skip
        _task(s, pid, plan.row_id, sec.row_id, "TSK-003")
        _task(s, pid, plan.row_id, sec.row_id, "TSK-004", acceptance="Сделать хорошо.")
        t1 = task_service.get(s, "TSK-001", project_id=pid)
        assert t1 is not None and t1.row_id is not None
        task_doc_service.put(
            s, project_id=pid, task_row_id=t1.row_id, key="design", title="Дизайн",
            body="Схема модулей задачи.", author=AUTHOR,
        )  # fmt: skip
        _question(s, pid, "Q-001", "TSK-001")
        return pid


@pytest.fixture
def s(factory: sessionmaker[Session], pid: ProjectId) -> Iterator[Session]:
    with transactional(factory) as session:
        yield session


def _packet(s: Session, pid: ProjectId, budget: int = 50_000) -> lc.PacketResult:
    lens, info = lenses.resolve_target(s, pid, T1)
    return lc.build(
        s, pid, lens, info, T1, chips=(), policy=POLICY, budget=lc.ContextBudget(budget)
    )


def test_context_packet(s: Session, pid: ProjectId) -> None:
    lens, info = lenses.resolve_target(s, pid, T1)
    assert (lens.name, info.ref, info.graph_ref, info.state) == (
        "task", "TSK-001", "task:TSK-001", "todo",
    )  # fmt: skip
    items = {i.ref: i for i in _packet(s, pid).items}
    target = items["task:TSK-001"]
    assert target.source == "target"
    assert "Описание задачи один." in target.body and "test_checkout" in target.body
    assert "блокер TSK-002 [todo]" in target.body
    assert "status: todo" in items["task:TSK-002"].body
    assert "Схема модулей" in items["task_doc:TSK-001/design"].body
    assert "question:Q-001" in items
    assert "task.created" in items["activity:task:TSK-001"].body

    for budget in (200, 400, 1000):
        small = _packet(s, pid, budget)
        assert sum(i.tokens for i in small.items) <= budget
        assert small.items[0].ref == "task:TSK-001"


def _rules(s: Session, pid: ProjectId, task_id: str) -> list[str]:
    return [g.rule for g in gap_card(s, pid, TargetRef("task", task_id)).gaps]


def test_gaps(s: Session, pid: ProjectId) -> None:
    assert _rules(s, pid, "TSK-003") == ["task.no_acceptance"]
    assert _rules(s, pid, "TSK-004") == ["task.acceptance_not_checkable"]
    assert _rules(s, pid, "TSK-001") == []  # вопрос открыт
    assert _rules(s, pid, "TSK-002") == []
    task_service.update_status(
        s,
        project_id=pid,
        task_id="TSK-002",
        new_status=TaskStatus.BLOCKED,
        author=AUTHOR,
        force=True,
    )
    assert _rules(s, pid, "TSK-002") == ["task.blocked_without_reason"]
    question_service.drop(s, project_id=pid, question_id="Q-001", author=AUTHOR, resolution="—")
    card = gap_card(s, pid, T1)
    assert [(g.rule, g.ref) for g in card.gaps] == [("task.question_resolved", "question:Q-001")]


def _cfg() -> Config:
    return Config(api_key="k", model="main-m", lite_model="lite-m")


async def test_generate_ops(factory: sessionmaker[Session], pid: ProjectId) -> None:
    assert lenses.LENSES["task"].ops["generate"] == (
        "task_update", "task_add_dependency", "question_create",
    )  # fmt: skip
    status = {
        "action": "propose",
        "proposals": [
            {"op": "task_update", "args": {"status": "done", "acceptance": "- [ ] x"},
             "rationale": "Закрыть", "basis": ["E1"]}
        ],
        "answer": [{"text": "Предлагаю.", "cites": []}],
    }  # fmt: skip
    adapter = ScriptedAdapter([json_action(READY), json_action(status), json_action(ANSWER)])
    res = await turn(
        factory, pid, adapter=adapter, caller=WRITER, cfg=_cfg(), target=T1,
        mode=AssistMode.GENERATE, text="Поправь критерии",
    )  # fmt: skip
    assert isinstance(res, TurnResult)
    system = adapter.calls[1]["messages"][0]["content"]
    for op in ("task_update", "task_add_dependency", "question_create"):
        assert f"\n- {op}(" in system
    assert "\n- task_create(" not in system
    repair = adapter.calls[2]["messages"][-1]["content"]
    assert "аргументы вне допустимого набора: ['status']" in repair
    with transactional(factory, commit=False) as s:
        assert s.scalars(select(AssistTurnModel)).one().repairs == 1
        assert approval_service.list_approvals(s, pid)["items"] == []


@pytest.mark.parametrize("closed", [TaskStatus.DONE, TaskStatus.CANCELLED])
def test_done_task_has_no_generate_actions(s: Session, pid: ProjectId, closed: TaskStatus) -> None:
    if closed is TaskStatus.DONE:
        task_service.complete(s, project_id=pid, task_id="TSK-003", author=AUTHOR)
    else:
        task_service.update_status(
            s, project_id=pid, task_id="TSK-003", new_status=closed, author=AUTHOR
        )
    target = TargetRef("task", "TSK-003")
    assert gap_card(s, pid, target).gaps == ()
    lens, info = lenses.resolve_target(s, pid, target)
    ops = lenses.ops_for(lens, info, lens.ops["generate"])
    assert ops == ()
    assert [a.name for a in lens.actions if a.mode is AssistMode.GENERATE and a.op in ops] == []
    # открытая задача — операции на месте
    lens, info = lenses.resolve_target(s, pid, TargetRef("task", "TSK-004"))
    assert lenses.ops_for(lens, info, lens.ops["generate"]) == lens.ops["generate"]
