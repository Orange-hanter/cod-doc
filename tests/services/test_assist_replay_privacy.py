"""ASI-089: текст, написанный до закрытия источника, не повторяется в запрос модели.

Реплика модели помнит источники, на которых построена (``payload.sources``); повтор в
историю хода, в итог сессии, в хвост прошлых сессий пакета и в ответ на замечание
перепроверяет их в момент повтора. Реплика без записанных источников — закрыта.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, update

from cod_doc.config import Config
from cod_doc.domain.entities import AssistMode, DocumentStatus, DocumentType
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import AssistSessionModel, DocumentModel, ProjectModel
from cod_doc.services import doc_service, question_service
from cod_doc.services.assist_service import TargetRef, TurnResult, close, store, summarize, turn
from cod_doc.services.assist_service.policy import Caller
from tests._scripted_adapter import ScriptedAdapter, json_action, text

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

WRITER = Caller("human:alice", "writer", frozenset({"alice"}))
Q1 = TargetRef("question", "Q-001")
SECRET = "ТАЙНА-R"
READ_R = {"action": "read", "calls": [{"tool": "doc_section_get", "args": {"doc_key": "r", "anchor": "a"}}]}  # fmt: skip
READY = {"action": "ready"}
QUOTE = {"action": "answer", "blocks": [{"text": f"Цитата: {SECRET} [E2]", "cites": []}]}
ANSWER = {"action": "answer", "blocks": [{"text": "Ок.", "cites": []}]}


def _cfg() -> Config:
    return Config(api_key="k", model="main-m", lite_model="lite-m")


@pytest.fixture
def factory(engine_with_schema: Any) -> sessionmaker[Session]:
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Any) -> int:
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        question_service.create(
            s, project_id=p.row_id, title="Q", question="?", author="human:alice",
            question_id="Q-001", owner="alice",
        )  # fmt: skip
        doc = doc_service.create(
            s, project_id=p.row_id, doc_key="r", title="R", type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE, author="human:alice", owner="human:alice",
            reindex=False,
        )  # fmt: skip
        assert doc.row_id is not None
        doc_service.add_section(
            s, project_id=p.row_id, document_id=doc.row_id, anchor="a", heading="A", level=2,
            position=0, body=SECRET, author="human:alice", reindex=False,
        )  # fmt: skip
        return p.row_id


def _script(*steps: dict[str, Any]) -> ScriptedAdapter:
    return ScriptedAdapter([json_action(s) for s in steps])


async def _turn(
    factory: sessionmaker[Session], pid: ProjectId, adapter: ScriptedAdapter, **kw: Any
) -> TurnResult:
    kw.setdefault("text", "Что там?")
    kw.setdefault("mode", AssistMode.DISCUSS)
    res = await turn(factory, pid, adapter=adapter, caller=WRITER, cfg=_cfg(), target=Q1, **kw)
    assert isinstance(res, TurnResult)
    return res


def _restrict(factory: sessionmaker[Session], key: str = "r") -> None:
    with transactional(factory) as s:
        s.execute(
            update(DocumentModel)
            .where(DocumentModel.doc_key == key)
            .values(sensitivity="restricted")
        )


def _sent(adapter: ScriptedAdapter) -> str:
    return json.dumps([c["messages"] for c in adapter.calls], ensure_ascii=False)


async def _quote_then_close_r(factory: sessionmaker[Session], pid: ProjectId) -> TurnResult:
    first = await _turn(factory, pid, _script(READ_R, READY, QUOTE))
    assert any(SECRET in m.body for m in first.messages if m.role.value == "agent")
    _restrict(factory)
    return first


async def test_history_hides_reply_whose_source_was_closed_since(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    await _quote_then_close_r(factory, pid)
    adapter = _script(READY, ANSWER)
    await _turn(factory, pid, adapter, text="А дальше?")
    sent = _sent(adapter)
    assert SECRET not in sent
    assert "section:r#a" not in sent  # индекс evidence не называет закрытый источник
    assert "Что там?" in sent  # реплики человека в истории остаются


async def test_history_keeps_reply_whose_sources_are_open(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    await _turn(factory, pid, _script(READ_R, READY, QUOTE))
    adapter = _script(READY, ANSWER)
    await _turn(factory, pid, adapter, text="А дальше?")
    assert SECRET in _sent(adapter)


async def test_history_hides_agent_reply_without_recorded_sources(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    """Реплика, записанная до ASI-089 (нет ``sources``), в запрос модели не повторяется."""
    await _turn(factory, pid, _script(READY, ANSWER))
    with transactional(factory) as s:
        row = s.scalars(select(AssistSessionModel)).one()
        store.append_message(
            s, row, turn=None, role="agent", kind="text", author="agent:assist",
            body=f"Старая реплика: {SECRET}", payload={"blocks": []}, now=datetime.now(UTC),
        )  # fmt: skip
    adapter = _script(READY, ANSWER)
    await _turn(factory, pid, adapter, text="А дальше?")
    assert SECRET not in _sent(adapter)


async def test_summarize_drops_reply_of_closed_source(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    first = await _quote_then_close_r(factory, pid)
    adapter = ScriptedAdapter([text("Итог.")])
    out = await summarize(
        factory, pid, first.session_id, caller=WRITER, adapter=adapter, cfg=_cfg()
    )
    assert out == "Итог."
    assert SECRET not in _sent(adapter) and "Что там?" in _sent(adapter)


async def test_summarize_regates_subject(factory: sessionmaker[Session], pid: ProjectId) -> None:
    """Предмет стал закрыт после хода: итог моделью не строится вовсе."""
    res = await turn(
        factory, pid, adapter=_script(READY, ANSWER), caller=WRITER, cfg=_cfg(),
        target=TargetRef("section", "r", anchor="a"), mode=AssistMode.DISCUSS, text="О чём секция?",
    )  # fmt: skip
    assert isinstance(res, TurnResult)
    _restrict(factory)
    adapter = ScriptedAdapter([text("Итог.")])
    assert (
        await summarize(factory, pid, res.session_id, caller=WRITER, adapter=adapter, cfg=_cfg())
        is None
    )
    assert adapter.calls == []


async def test_past_session_tail_hides_reply_of_closed_source(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    first = await _quote_then_close_r(factory, pid)
    with transactional(factory) as s:
        close(s, pid, first.session_id, caller=WRITER, cfg=_cfg(), summary="—")
    adapter = _script(READY, ANSWER)
    await _turn(factory, pid, adapter, text="Новая сессия")
    sent = _sent(adapter)
    assert "Что там?" in sent  # хвост прошлой сессии в пакете есть
    assert SECRET not in sent


async def test_reply_to_model_remark_regates_its_sources(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    """Замечание модели названо по открытому предмету, но построено на закрытом R."""
    remark = {
        "action": "answer",
        "blocks": [{"text": "Проверил.", "cites": []}],
        "remarks": [
            {"severity": "warn", "text": f"{SECRET} противоречит", "ref": "question:Q-001",
             "cites": ["E2"]}
        ],
    }  # fmt: skip
    first = await _turn(factory, pid, _script(READ_R, READY, remark), mode=AssistMode.CHECK)
    seq = next(m.seq for m in first.messages if m.kind.value == "remark" and SECRET in m.body)
    _restrict(factory)
    adapter = _script(READY, ANSWER)
    await _turn(factory, pid, adapter, text="Исправь", reply_to=seq)
    assert SECRET not in _sent(adapter)
