"""ASI-068: линза ``plan`` — декомпозиция, критический путь, пробелы (RFC 37 §3.3, §14)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.config import Config
from cod_doc.domain.entities import (
    AssistMode,
    DocumentStatus,
    DocumentType,
    EntityKind,
    Priority,
    TaskType,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    AssistPolicyModel,
    AssistSessionModel,
    AssistTurnModel,
    DependencyModel,
    PlanModel,
    ProjectModel,
    TaskModel,
)
from cod_doc.services import (
    approval_service,
    doc_service,
    llm_privacy,
    plan_service,
    revision_service,
    task_service,
)
from cod_doc.services.assist_service import TargetRef, lenses, proposals, turn_start
from cod_doc.services.assist_service import gaps as gap_card
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service.errors import AssistTargetError
from cod_doc.services.assist_service.policy import Caller
from tests._json import as_json

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
WRITER = Caller(AUTHOR, "writer", frozenset({"alice"}))
POLICY = llm_privacy.load_policy(None)
PLAN = TargetRef("plan", "pl")
ACC = "- [ ] test_ok"


@pytest.fixture
def factory(engine_with_schema: Any) -> sessionmaker[Session]:
    return make_session_factory(engine_with_schema)


def _task(s: Session, pid: ProjectId, letter: str, tid: str, **kw: Any) -> None:
    plan_id = plan_service.require_plan_in_project(s, pid, "pl")
    sec = plan_service.get_section_by_letter(s, plan_id, letter, project_id=pid)
    assert sec is not None and sec.row_id is not None
    task_service.create(
        s, project_id=pid, plan_id=plan_id, section_id=sec.row_id, task_id=tid,
        title=f"Задача {tid}", type=TaskType.FEATURE, priority=Priority.MEDIUM, author=AUTHOR,
        **kw,
    )  # fmt: skip


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Any) -> int:
    """План ``pl``: A — цепочка PL-001 → PL-002, B — без задач, C — PL-003 без acceptance."""
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        pid = p.row_id
        s.add(AssistPolicyModel(project_id=pid, access_level="draft", changed_by="x"))
        plan_service.create_plan(s, project_id=pid, scope="pl", principle="Принцип", author=AUTHOR)
        for letter in "ABC":
            plan_service.create_section(
                s, project_id=pid, plan_scope="pl", letter=letter, title=f"Секция {letter}",
                author=AUTHOR,
            )  # fmt: skip
        _task(s, pid, "A", "PL-001", acceptance=ACC)
        _task(s, pid, "A", "PL-002", acceptance=ACC, blocked_by=["PL-001"])
        _task(s, pid, "C", "PL-003")
        doc = doc_service.create(
            s, project_id=pid, doc_key="pl-doc", title="Документ плана", type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE, author=AUTHOR, owner=AUTHOR, reindex=False,
            preamble="Зачем этот план.",
        )  # fmt: skip
        s.scalars(select(PlanModel)).one().parent_doc_id = doc.row_id
        return pid


@pytest.fixture
def s(factory: sessionmaker[Session], pid: ProjectId) -> Iterator[Session]:
    with transactional(factory) as session:
        yield session


def test_resolve_by_scope(s: Session, pid: ProjectId) -> None:
    lens, info = lenses.resolve_target(s, pid, PLAN)
    row = s.scalars(select(PlanModel)).one()
    head = revision_service.head_for_entity(s, EntityKind.PLAN, row.row_id, project_id=pid)
    assert lens.name == "plan"
    assert (info.kind, info.ref, info.uid, info.head_revision) == ("plan", "pl", row.uid, head)
    assert info.graph_ref == "plan:pl"
    assert info.ref != str(row.row_id)
    with pytest.raises(AssistTargetError):
        lenses.resolve_target(s, pid, TargetRef("plan", "nope"))
    with pytest.raises(AssistTargetError):
        lenses.resolve_target(s, pid, TargetRef("plan", str(row.row_id)))


def _packet(
    s: Session, pid: ProjectId, budget: int = 50_000, policy: llm_privacy.PrivacyPolicy = POLICY
) -> lc.PacketResult:
    lens, info = lenses.resolve_target(s, pid, PLAN)
    return lc.build(
        s, pid, lens, info, PLAN, chips=(), policy=policy, budget=lc.ContextBudget(budget)
    )


def test_context_packet(s: Session, pid: ProjectId) -> None:
    items = {i.ref: i for i in _packet(s, pid).items}
    body = items["plan:pl"].body
    assert "A Секция A: всего 2, сделано 0" in body
    assert "B Секция B: всего 0, сделано 0" in body
    assert "критический путь: PL-001 → PL-002" in body
    assert "готовы: PL-001" in body and "PL-003" in body.split("готовы:")[1].splitlines()[0]
    assert "без критериев приёмки:\n- PL-003 Задача PL-003" in body
    assert "Зачем этот план." in items["document:pl-doc"].body
    assert not any(str(i.ref).startswith("task:") for i in items.values())  # тел задач нет
    closed = _packet(s, pid, policy=llm_privacy.load_policy(None, extra_ignore=["doc:pl-doc"]))
    assert "document:pl-doc" not in {i.ref for i in closed.items}
    assert ("document:pl-doc", "llm-ignore") in closed.refused

    for n in range(4, 124):  # 120 задач сверх фикстуры
        _task(s, pid, "C", f"PL-{n:03d}")
    for budget in (300, 2000, 12_000):
        packet = _packet(s, pid, budget)
        assert sum(i.tokens for i in packet.items) <= budget
        assert packet.items[0].ref == "plan:pl"
    ready = _packet(s, pid).items[0].body.split("готовы: ")[1].splitlines()[0]
    assert len(ready.split(", ")) == lc.READY_MAX


def _gaps(s: Session, pid: ProjectId) -> dict[str, tuple[str, str | None]]:
    return {g.rule: (g.text, g.ref) for g in gap_card(s, pid, PLAN).gaps}


def test_gaps(s: Session, pid: ProjectId) -> None:
    got = _gaps(s, pid)
    assert got["plan.empty_section"] == ("Секции без задач: 1 — B.", "plan_section:pl#B")
    assert got["plan.task_without_acceptance"][1] == "task:PL-003"
    assert got["plan.isolated_task"] == (
        "Открытые задачи без зависимостей вне критического пути: 1 — PL-003.", "task:PL-003",
    )  # fmt: skip
    assert "plan.cycle" not in got

    for n in range(4, 11):
        _task(s, pid, "B", f"PL-{n:03d}")
    got = _gaps(s, pid)
    assert "plan.empty_section" not in got
    text, ref = got["plan.task_without_acceptance"]
    assert text == (
        "Открытые задачи без критериев приёмки: 8 — PL-003, PL-004, PL-005, PL-006, PL-007 и ещё 3."
    )
    assert ref == "task:PL-003"

    ids = {r.task_id: r.row_id for r in s.execute(select(TaskModel.task_id, TaskModel.row_id))}
    s.add(DependencyModel(from_task_id=ids["PL-001"], to_task_id=ids["PL-002"], kind="blocks"))
    s.flush()
    assert _gaps(s, pid)["plan.cycle"][0].startswith("Циклы зависимостей: 1 — ")


def test_generate_ops(factory: sessionmaker[Session], pid: ProjectId) -> None:
    lens = lenses.LENSES["plan"]
    assert lens.ops["generate"] == ("task_create", "task_add_dependency", "question_create")
    cfg = Config(api_key="k", model="main-m", lite_model="lite-m")
    draft = {"section_letter": "B", "title": "Покрыть секцию B", "type": "feature",
             "priority": "medium", "acceptance": ACC}  # fmt: skip
    with transactional(factory) as s:
        turn_start(
            s, pid, text="Дыры", mode=AssistMode.GENERATE, caller=WRITER, target=PLAN, cfg=cfg
        )
        _, info = lenses.resolve_target(s, pid, PLAN)
        (out,) = proposals.propose(
            s, pid, row=s.scalars(select(AssistSessionModel)).one(),
            turn=s.scalars(select(AssistTurnModel)).one(), target=info,
            allowed_ops=lens.ops["generate"], cfg=cfg.assist,
            policy=llm_privacy.load_policy(None),
            drafts=[proposals.ProposalDraft("task_create", as_json(draft), "Нет задач", ("E1",))],
        )  # fmt: skip
        assert out.outcome == "created", out.detail
        (approval,) = approval_service.list_approvals(s, pid)["items"]
        assert approval["payload"]["args"] == {**draft, "plan_scope": "pl"}
