"""ASI-070: линза ``adr`` — альтернативы, последствия, соседние решения (RFC 37 §3.3, §14, §22)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.config import Config
from cod_doc.domain.entities import (
    AssistMode,
    DocumentStatus,
    DocumentType,
    Priority,
    QuestionLinkKind,
    QuestionRelation,
    TaskType,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    AssistPolicyModel,
    AssistSessionModel,
    AssistTurnModel,
    ProjectModel,
)
from cod_doc.services import (
    adr_service,
    approval_service,
    doc_service,
    llm_privacy,
    plan_service,
    question_service,
    task_service,
)
from cod_doc.services.assist_service import TargetRef, lenses, proposals, turn_start
from cod_doc.services.assist_service import gaps as gap_card
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service.citations import Block
from cod_doc.services.assist_service.policy import Caller
from tests._json import as_json

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
WRITER = Caller(AUTHOR, "writer", frozenset({"alice"}))
POLICY = llm_privacy.load_policy(None)
A1 = TargetRef("adr", "ADR-001")
ALTS = "- Postgres\n- SQLite"
CONS = "Один файл БД.\n\n### Критерии пересмотра\n\nБольше 10 писателей."


def _adr(s: Session, pid: ProjectId, adr_id: str, status: str = "proposed", **kw: Any) -> None:
    adr_service.create(
        s, project_id=pid, adr_id=adr_id, title=f"Решение {adr_id}", status=status,
        decision=f"Берём SQLite ({adr_id}).", author=AUTHOR, **kw,
    )  # fmt: skip


@pytest.fixture
def factory(engine_with_schema: Any) -> sessionmaker[Session]:
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Any) -> int:
    """ADR-001 (proposed, полный) заменяет ADR-000 и уточняет ADR-002; на него ссылаются."""
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        pid = p.row_id
        s.add(AssistPolicyModel(project_id=pid, access_level="draft", changed_by="x"))
        _adr(s, pid, "ADR-001", context="Нужна БД.", alternatives=ALTS, consequences=CONS)
        _adr(s, pid, "ADR-000", status="accepted")
        _adr(s, pid, "ADR-002", status="accepted")
        adr_service.supersede(
            s, project_id=pid, superseding_adr_id="ADR-001", superseded_adr_id="ADR-000",
            author=AUTHOR,
        )  # fmt: skip
        adr_service.relate(
            s, project_id=pid, from_adr_id="ADR-001", to_adr_id="ADR-002", kind="amends",
            author=AUTHOR,
        )  # fmt: skip
        plan = plan_service.create_plan(
            s, project_id=pid, scope="pl", principle=None, author=AUTHOR
        )
        sec = plan_service.create_section(
            s, project_id=pid, plan_scope="pl", letter="A", title="A", author=AUTHOR
        )
        assert plan.row_id is not None and sec.row_id is not None
        task_service.create(
            s, project_id=pid, plan_id=plan.row_id, section_id=sec.row_id, task_id="TSK-001",
            title="Перейти на SQLite", type=TaskType.FEATURE, priority=Priority.MEDIUM,
            author=AUTHOR, description="По ADR-001.",
        )  # fmt: skip
        question_service.create(
            s, project_id=pid, title="Какая БД?", question="?", author=AUTHOR, question_id="Q-001"
        )
        question_service.link(
            s, project_id=pid, question_id="Q-001", to_kind=QuestionLinkKind.ADR,
            to_ref="ADR-001", relation=QuestionRelation.RESOLVED_BY, author=AUTHOR,
        )  # fmt: skip
        doc = doc_service.create(
            s, project_id=pid, doc_key="arch", title="Архитектура", type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE, author=AUTHOR, owner=AUTHOR, reindex=False,
        )  # fmt: skip
        assert doc.row_id is not None
        doc_service.add_section(
            s, project_id=pid, document_id=doc.row_id, anchor="db", heading="Хранилище",
            level=2, position=0, body="Решение — ADR-001.", author=AUTHOR, reindex=False,
        )  # fmt: skip
        return pid


@pytest.fixture
def s(factory: sessionmaker[Session], pid: ProjectId) -> Iterator[Session]:
    with transactional(factory) as session:
        yield session


def _packet(s: Session, pid: ProjectId, budget: int = 50_000) -> lc.PacketResult:
    lens, info = lenses.resolve_target(s, pid, A1)
    return lc.build(
        s, pid, lens, info, A1, chips=(), policy=POLICY, budget=lc.ContextBudget(budget)
    )


def test_context_packet(s: Session, pid: ProjectId) -> None:
    lens, info = lenses.resolve_target(s, pid, A1)
    assert (lens.name, info.ref, info.graph_ref, info.state) == (
        "adr", "ADR-001", "adr:ADR-001", "proposed",
    )  # fmt: skip
    items = {i.ref: i for i in _packet(s, pid).items}
    target = items["adr:ADR-001"].body
    assert "status: proposed" in target and "Берём SQLite (ADR-001)." in target
    assert "Postgres" in target and "Больше 10 писателей" in target
    for neighbour, status in (("ADR-000", "superseded"), ("ADR-002", "accepted")):
        body = items[f"adr:{neighbour}"].body
        assert f"Решение {neighbour}" in body and f"status: {status}" in body
        assert f"Берём SQLite ({neighbour})." in body
    assert "TSK-001" in items["task:TSK-001"].body
    assert "question:Q-001" in items
    assert "Хранилище" in (items["section:arch#db"].title or "")
    for budget in (300, 1000):
        small = _packet(s, pid, budget)
        assert sum(i.tokens for i in small.items) <= budget
        assert small.items[0].ref == "adr:ADR-001"


def _rules(s: Session, pid: ProjectId, adr_id: str) -> set[str]:
    return {g.rule for g in gap_card(s, pid, TargetRef("adr", adr_id)).gaps}


def test_gaps(s: Session, pid: ProjectId) -> None:
    assert _rules(s, pid, "ADR-001") == set()
    assert _rules(s, pid, "ADR-002") == {
        "adr.few_alternatives", "adr.no_consequences", "adr.no_revisit_criteria",
    }  # fmt: skip
    _adr(s, pid, "ADR-003", alternatives="- только одна", consequences="Плюсы.")
    assert _rules(s, pid, "ADR-003") == {"adr.few_alternatives", "adr.no_revisit_criteria"}
    # разделы заголовками в теле решения, английские названия
    _adr(
        s, pid, "ADR-004",
        context="## Options considered\n\n### A\n\n### B\n\n## Consequences\n\nFast.\n\n"
        "## Revisit criteria\n\nLoad > 10.",
    )  # fmt: skip
    assert _rules(s, pid, "ADR-004") == set()
    _adr(s, pid, "ADR-005", context="## Альтернативы\n\n1. одна", consequences="x")
    assert _rules(s, pid, "ADR-005") == {"adr.few_alternatives", "adr.no_revisit_criteria"}


@pytest.mark.parametrize("status", ["proposed", "accepted", "deprecated", "superseded"])
def test_generate_ops_depend_on_status(s: Session, pid: ProjectId, status: str) -> None:
    _adr(s, pid, "ADR-009", status=status)
    lens, info = lenses.resolve_target(s, pid, TargetRef("adr", "ADR-009"))
    ops = lenses.ops_for(lens, info, lens.ops["generate"])
    shown = {a.name for a in lens.actions if a.mode is AssistMode.GENERATE and a.op in ops}
    if status == "proposed":
        assert ops == ("adr_update", "relate", "question_create")
        assert shown == {"alternatives", "consequences"}
    else:
        assert ops == ("relate", "question_create")
        assert shown == set()


def test_unconfirmed_blocks_dropped_from_adr_update(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    cfg = Config(api_key="k", model="main-m", lite_model="lite-m")
    blocks = {
        "alternatives": [
            Block("- MySQL: дороже в эксплуатации", ("E1",), True),
            Block("- Redis: наверное, тоже", (), False),
        ]
    }
    with transactional(factory) as s:
        turn_start(s, pid, text="Альтернативы", mode=AssistMode.GENERATE, caller=WRITER,
                   target=A1, cfg=cfg)  # fmt: skip
        lens, info = lenses.resolve_target(s, pid, A1)
        (out,) = proposals.propose(
            s, pid, row=s.scalars(select(AssistSessionModel)).one(),
            turn=s.scalars(select(AssistTurnModel)).one(), target=info,
            allowed_ops=lenses.ops_for(lens, info, lens.ops["generate"]), cfg=cfg.assist,
            policy=llm_privacy.load_policy(None),
            drafts=[proposals.ProposalDraft("adr_update", {}, "Альтернативы", ("E1",), blocks)],
        )  # fmt: skip
        assert out.outcome == "created", out.detail
        assert out.dropped_blocks == ("- Redis: наверное, тоже",)
        (approval,) = as_json(approval_service.list_approvals(s, pid))["items"]
        args = approval["payload"]["args"]
        assert args["adr_id"] == "ADR-001"
        assert "MySQL" in args["alternatives"] and "Redis" not in args["alternatives"]
