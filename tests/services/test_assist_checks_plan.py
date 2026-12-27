"""ASI-079: детерминированные замечания линзы ``plan`` — по одному правилу на условие."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.config import Config
from cod_doc.domain.entities import AssistMode, Priority, TaskStatus, TaskType
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import AssistPolicyModel, DependencyModel, ProjectModel, TaskModel
from cod_doc.services import plan_service, task_service
from cod_doc.services.assist_service import TargetRef, TurnResult, lens_context, turn
from cod_doc.services.assist_service.checks import Remark, run_checks
from cod_doc.services.assist_service.lenses import resolve_target
from cod_doc.services.assist_service.policy import Caller
from tests._json import as_json
from tests._scripted_adapter import ScriptedAdapter, json_action

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
ACC = "- [ ] test_ok"


@pytest.fixture
def s(engine_with_schema: Any) -> Iterator[Session]:
    with transactional(make_session_factory(engine_with_schema)) as session:
        yield session


@pytest.fixture
def pid(s: Session, tmp_path: Any) -> int:
    """План ``pl``: секция A с цепочкой PL-001 → PL-002, обе с acceptance."""
    p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
    s.add(p)
    s.flush()
    plan_service.create_plan(s, project_id=p.row_id, scope="pl", principle=None, author=AUTHOR)
    _section(s, p.row_id, "A")
    _task(s, p.row_id, "A", "PL-001", acceptance=ACC)
    _task(s, p.row_id, "A", "PL-002", acceptance=ACC, blocked_by=["PL-001"])
    return p.row_id


def _section(s: Session, pid: ProjectId, letter: str) -> None:
    plan_service.create_section(
        s, project_id=pid, plan_scope="pl", letter=letter, title=f"Секция {letter}", author=AUTHOR
    )


def _task(s: Session, pid: ProjectId, letter: str, tid: str, **kw: Any) -> None:
    plan_id = plan_service.require_plan_in_project(s, pid, "pl")
    sec = plan_service.get_section_by_letter(s, plan_id, letter, project_id=pid)
    assert sec is not None and sec.row_id is not None
    task_service.create(
        s, project_id=pid, plan_id=plan_id, section_id=sec.row_id, task_id=tid,
        title=f"Задача {tid}", type=TaskType.FEATURE, priority=Priority.MEDIUM, author=AUTHOR,
        **kw,
    )  # fmt: skip


def _remarks(s: Session, pid: ProjectId) -> dict[str, Remark]:
    lens, info = resolve_target(s, pid, TargetRef("plan", "pl"))
    found = run_checks(s, pid, lens, info)
    by_rule = {r.rule: r for r in found}
    assert len(by_rule) == len(found)  # агрегировано: одно замечание на правило
    return by_rule


def test_clean_plan_has_no_remarks(s: Session, pid: ProjectId) -> None:
    assert _remarks(s, pid) == {}


def test_plan_rules(s: Session, pid: ProjectId) -> None:
    _section(s, pid, "B")  # пустая секция
    for n in range(3, 10):
        _task(s, pid, "A", f"PL-{n:03d}")  # без acceptance и без рёбер
    got = _remarks(s, pid)

    empty = got["plan.empty_section"]
    assert (empty.severity, empty.ref) == ("warn", "plan_section:pl#B")
    no_acc = got["plan.task_without_acceptance"]
    assert no_acc.severity == "warn"
    assert "7 — PL-003, PL-004, PL-005, PL-006, PL-007 и ещё 2" in no_acc.text
    isolated = got["plan.isolated_task"]
    assert (isolated.severity, isolated.ref) == ("info", "task:PL-003")
    assert "plan.cycle" not in got and "plan.done_with_open_blockers" not in got


def test_cycle_is_error(s: Session, pid: ProjectId) -> None:
    ids = {r.task_id: r.row_id for r in s.execute(select(TaskModel.task_id, TaskModel.row_id))}
    s.add(DependencyModel(from_task_id=ids["PL-001"], to_task_id=ids["PL-002"], kind="blocks"))
    s.flush()
    cycle = _remarks(s, pid)["plan.cycle"]
    assert cycle.severity == "error"
    assert "PL-001" in cycle.text and "PL-002" in cycle.text


def test_done_with_open_blockers(s: Session, pid: ProjectId) -> None:
    s.scalars(select(TaskModel).where(TaskModel.task_id == "PL-002")).one().status = TaskStatus.DONE
    s.flush()
    got = _remarks(s, pid)["plan.done_with_open_blockers"]
    assert (got.severity, got.ref) == ("warn", "task:PL-002")
    assert "1 — PL-002" in got.text


def test_aggregate_names_every_source(s: Session, pid: ProjectId) -> None:
    for n in range(3, 10):
        _task(s, pid, "A", f"PL-{n:03d}")
    no_acc = _remarks(s, pid)["plan.task_without_acceptance"]
    # в тексте — первые пять, гейт приватности видит все семь
    assert no_acc.sources == tuple(f"task:PL-{n:03d}" for n in range(3, 10))


async def test_aggregate_with_closed_source_skips_prompt(
    engine_with_schema: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Агрегат называет закрытый объект не первым — в промпт замечание не идёт."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        s.add(AssistPolicyModel(project_id=p.row_id, access_level="draft", changed_by="x"))
        plan_service.create_plan(s, project_id=p.row_id, scope="pl", principle=None, author=AUTHOR)
        _section(s, p.row_id, "A")
        for n in range(1, 4):
            _task(s, p.row_id, "A", f"PL-{n:03d}")
        pid = p.row_id
    real = lens_context.source_closed

    def closed(session: Session, project_id: ProjectId, ref: str, policy: Any) -> Any:
        # задачи llm-ignore сейчас не закрывает: закрытость имитируется на одной из них
        return "llm-ignore" if ref == "task:PL-003" else real(session, project_id, ref, policy)

    monkeypatch.setattr(lens_context, "source_closed", closed)
    adapter = ScriptedAdapter([json_action({"action": "answer", "blocks": []})])
    res = await turn(
        factory, pid, adapter=adapter, caller=Caller(AUTHOR, "writer", frozenset({"alice"})),
        cfg=Config(api_key="k", model="main-m", lite_model="lite-m"),
        target=TargetRef("plan", "pl"), mode=AssistMode.CHECK, text="проверь",
    )  # fmt: skip
    assert isinstance(res, TurnResult)
    sent = adapter.calls[0]["messages"][1]["content"]
    assert "plan.isolated_task" not in sent and "plan.task_without_acceptance" not in sent
    rules = {as_json(m.payload)["rule"] for m in res.messages if m.kind.value == "remark"}
    assert {"plan.isolated_task", "plan.task_without_acceptance"} <= rules  # лента — человеку
