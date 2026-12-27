"""ASI-078: режим check — детерминированные замечания до LLM, затем модель (RFC 37 §10, §13.4)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.config import Config
from cod_doc.domain.entities import (
    AssistMode,
    AssistStopped,
    DocumentStatus,
    DocumentType,
    Sensitivity,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    ActivityEventModel,
    AssistPolicyModel,
    AssistTurnModel,
    ProjectModel,
)
from cod_doc.services import activity_service, approval_service, doc_service
from cod_doc.services.assist_service import TargetRef, TurnResult, checks, turn
from cod_doc.services.assist_service.checks import Remark
from cod_doc.services.assist_service.policy import Caller
from tests._json import as_json
from tests._scripted_adapter import ScriptedAdapter, json_action

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.entities import AssistMessage
    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
WRITER = Caller(AUTHOR, "writer", frozenset({"alice"}))
DOC = TargetRef("document", "d")
READY = {"action": "ready"}
BLOCK = "Детерминированные проверки"
RULES = ("document.draft_not_ready", "document.number_without_link", "document.broken_links")
MODEL_REMARK = {
    "action": "answer",
    "blocks": [{"text": "Проверил.", "cites": []}],
    "remarks": [
        {"severity": "warn", "text": "Противоречие.", "ref": "section:d#s0", "cites": ["E1"]}
    ],
}


@pytest.fixture
def factory(engine_with_schema: Any) -> sessionmaker[Session]:
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Any) -> int:
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        s.add(AssistPolicyModel(project_id=p.row_id, access_level="draft", changed_by="x"))
        doc = doc_service.create(
            s, project_id=p.row_id, doc_key="d", title="D", type=DocumentType.JOURNAL,
            status=DocumentStatus.DRAFT, author=AUTHOR, owner=AUTHOR, reindex=False,
        )  # fmt: skip
        assert doc.row_id is not None
        for pos, body in enumerate(("Рост на 40%.\n\nСм. [[doc:nope]].", "")):
            doc_service.add_section(
                s, project_id=p.row_id, document_id=doc.row_id, anchor=f"s{pos}",
                heading=f"S{pos}", level=2, position=pos, body=body, author=AUTHOR, reindex=False,
            )  # fmt: skip
        return p.row_id


def _cfg() -> Config:
    return Config(api_key="k", model="main-m", lite_model="lite-m")


async def _turn(
    factory: sessionmaker[Session], pid: ProjectId, adapter: ScriptedAdapter, mode: AssistMode
) -> TurnResult:
    res = await turn(
        factory, pid, adapter=adapter, caller=WRITER, cfg=_cfg(), target=DOC, mode=mode,
        text="проверь",
    )  # fmt: skip
    assert isinstance(res, TurnResult)
    return res


def _remarks(res: TurnResult) -> list[AssistMessage]:
    return [m for m in res.messages if m.kind.value == "remark"]


async def test_deterministic_remarks_without_llm(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    adapter = ScriptedAdapter([])  # любой вызов — ошибка
    res = await _turn(factory, pid, adapter, AssistMode.CHECK)
    assert res.stopped is AssistStopped.ERROR
    remarks = _remarks(res)
    assert {as_json(m.payload)["rule"] for m in remarks} == set(RULES)
    assert all(as_json(m.payload)["cites"] for m in remarks)
    # замечания записаны до первого вызова: модель уже получила их в промпте
    assert adapter.calls and all(r in adapter.calls[0]["messages"][1]["content"] for r in RULES)
    with transactional(factory, commit=False) as s:
        (event,) = as_json(activity_service.list_events(s, pid, kind="assist.turn"))["items"]
    assert event["payload"]["returned"]["remarks"] == len(remarks)


async def test_remarks_precede_model_and_reach_prompt(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    adapter = ScriptedAdapter([json_action(READY), json_action(MODEL_REMARK)])
    res = await _turn(factory, pid, adapter, AssistMode.CHECK)
    assert res.stopped is AssistStopped.ANSWERED
    packet = adapter.calls[0]["messages"][1]["content"]
    assert BLOCK in packet
    assert packet.index(BLOCK) < packet.index("Индекс evidence")
    assert all(r in packet for r in RULES)
    remarks = _remarks(res)
    assert len(remarks) == len(RULES) + 1
    model = remarks[-1]
    assert model.body == "Противоречие." and "rule" not in model.payload  # type: ignore[operator]
    assert remarks[0].seq < next(
        m.seq for m in res.messages if m.kind.value == "text" and m.role.value == "agent"
    )


@pytest.mark.parametrize("mode", [AssistMode.DISCUSS, AssistMode.GENERATE])
async def test_model_remarks_rejected_outside_check(
    factory: sessionmaker[Session], pid: ProjectId, mode: AssistMode
) -> None:
    adapter = ScriptedAdapter([json_action(READY), json_action(MODEL_REMARK)])
    res = await _turn(factory, pid, adapter, mode)
    assert res.stopped is AssistStopped.ANSWERED
    assert _remarks(res) == []
    assert BLOCK not in adapter.calls[0]["messages"][1]["content"]


async def test_check_has_no_proposals(factory: sessionmaker[Session], pid: ProjectId) -> None:
    propose = {
        "action": "propose",
        "proposals": [
            {"op": "section_add", "args": {"heading": "X", "body": "Y"},
             "rationale": "—", "basis": ["E1"]}
        ],
        "answer": [{"text": "Предлагаю.", "cites": []}],
    }  # fmt: skip
    adapter = ScriptedAdapter([json_action(READY), json_action(propose), json_action(MODEL_REMARK)])
    res = await _turn(factory, pid, adapter, AssistMode.CHECK)
    assert res.stopped is AssistStopped.ANSWERED
    assert "недоступно" in adapter.calls[2]["messages"][-1]["content"]
    with transactional(factory, commit=False) as s:
        assert s.scalars(select(AssistTurnModel)).one().repairs == 1
        assert approval_service.list_approvals(s, pid)["items"] == []


async def test_remarks_reach_model_through_privacy(
    factory: sessionmaker[Session], pid: ProjectId, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Замечание о закрытом источнике в промпт не идёт; секреты в тексте замаскированы."""
    with transactional(factory) as s:
        doc_service.create(
            s, project_id=pid, doc_key="secret", title="S", type=DocumentType.JOURNAL,
            status=DocumentStatus.ACTIVE, author=AUTHOR, owner=AUTHOR, reindex=False,
            sensitivity=Sensitivity.RESTRICTED,
        )  # fmt: skip
    fixed = (
        Remark("x.closed", "warn", "Тайный абзац секрета.", "section:secret#a"),
        Remark("x.masked", "info", "Строка postgres://u:hunter2pass@db/x в тексте.", "document:d"),
        # ASI-079: предмет открыт, но текст называет закрытый источник
        Remark(
            "x.mentions",
            "warn",
            "Ссылаются: secret#a.",
            "document:d",
            sources=("section:secret#a",),
        ),
    )
    monkeypatch.setattr(checks, "run_checks", lambda *_a: fixed)
    adapter = ScriptedAdapter([json_action(READY), json_action(MODEL_REMARK)])
    res = await _turn(factory, pid, adapter, AssistMode.CHECK)
    sent = adapter.calls[0]["messages"][1]["content"]
    assert "x.masked" in sent and "hunter2pass" not in sent
    assert "x.closed" not in sent and "Тайный" not in sent
    assert "x.mentions" not in sent and "secret#a" not in sent
    rules = {as_json(m.payload)["rule"] for m in _remarks(res)[:3]}
    assert rules == {"x.closed", "x.masked", "x.mentions"}  # лента — человеку, не модели
    with transactional(factory, commit=False) as s:
        payload = s.scalars(
            select(ActivityEventModel.payload).where(ActivityEventModel.kind == "assist.turn")
        ).one()
    # замечание замаскировал первый рубеж: второй рубеж шлюза не сработал
    assert as_json(payload)["masked"] >= 1
    assert payload["masked_guard"] == 0
