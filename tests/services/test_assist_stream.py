"""ASI-082: поток финального ответа — разбор блоков, концентратор чанков, ход с потоком и без."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, update

from cod_doc.agent.adapters.base import (
    AdapterCapabilities,
    ChatChunk,
    ChatResponse,
    FunctionCall,
    ToolCall,
)
from cod_doc.config import Config
from cod_doc.domain.entities import AssistMode
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import AssistTurnModel, ProjectModel
from cod_doc.services import llm_spend, question_service
from cod_doc.services.assist_service import TargetRef, TurnTicket, protocol, streaming, turn
from cod_doc.services.assist_service.policy import Caller
from cod_doc.services.assist_service.protocol import StreamEvent
from tests._alembic import run_alembic
from tests._json import as_json
from tests._scripted_adapter import ScriptedAdapter, json_action

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.assist_service import TurnResult

WRITER = Caller("human:alice", "writer", frozenset({"alice"}))
STREAMING = AdapterCapabilities(json_mode=True, streaming=True)
READ_Q2 = {"action": "read", "calls": [{"tool": "question_get", "args": {"question_id": "Q-002"}}]}
READY = {"action": "ready"}
ASK = {"action": "ask", "ask": "Какой?", "why": "Нужно", "options": ["Первый", "Второй"]}
ANSWER = {
    "action": "answer",
    "blocks": [
        {"text": "Решено [E2].", "cites": []},
        {"text": "Без цитаты.", "cites": ["E99"]},
        {"text": "Третий <b>блок</b>.", "cites": ["E1"]},
    ],
}
SAMPLE = {
    "action": "answer",
    "blocks": [{"text": "A", "cites": ["E1"]}, {"text": "B", "cites": []}],
}


def _cfg(*, stream: bool) -> Config:
    cfg = Config(api_key="k", model="main-m", lite_model="lite-m")
    cfg.assist.stream = stream
    return cfg


def _seed(factory: sessionmaker[Session], root: Path) -> ProjectId:
    with transactional(factory) as s:
        p = ProjectModel(
            uid="proj-stream", slug="p", title="P", root_path=str(root), config_json={}
        )
        s.add(p)
        s.flush()
        for qid in ("Q-001", "Q-002"):
            question_service.create(
                s, project_id=p.row_id, title=qid, question="?", author="human:alice",
                question_id=qid, owner="alice",
            )  # fmt: skip
        return p.row_id


def _db(tmp_path: Path, name: str) -> tuple[sessionmaker[Session], ProjectId]:
    url = f"sqlite:///{tmp_path / name}"
    run_alembic("upgrade", "head", db_url=url)
    factory = make_session_factory(make_engine(url))
    return factory, _seed(factory, tmp_path)


@pytest.fixture
def db(tmp_path: Path) -> tuple[sessionmaker[Session], ProjectId]:
    return _db(tmp_path, "a.db")


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> list[StreamEvent]:
    seen: list[StreamEvent] = []
    original = streaming.publish

    def spy(key: streaming.TurnKey, event: StreamEvent) -> None:
        seen.append(event)
        original(key, event)

    monkeypatch.setattr(streaming, "publish", spy)
    return seen


def _adapter(*steps: Any, streaming_ok: bool = True) -> ScriptedAdapter:
    return ScriptedAdapter(
        [json_action(s) if isinstance(s, dict) else s for s in steps],
        capabilities=STREAMING if streaming_ok else None,
        chunk_chars=7,
    )


async def _turn(
    factory: sessionmaker[Session], pid: ProjectId, adapter: ScriptedAdapter, **kw: Any
) -> Any:
    kw.setdefault("cfg", _cfg(stream=True))
    kw.setdefault("target", None if "session_id" in kw else TargetRef("question", "Q-001"))
    return await turn(
        factory, pid, text="Что решено?", mode=AssistMode.DISCUSS, caller=WRITER,
        adapter=adapter, **kw,
    )  # fmt: skip


def _pieces(text: str, n: int = 7) -> list[str]:
    return [text[i : i + n] for i in range(0, len(text), n)]


def _fed(feed: Any, pieces: list[Any], text: Any) -> tuple[list[StreamEvent], str]:
    """События и то, что было подано к моменту первого события."""
    events: list[StreamEvent] = []
    fed, first = "", ""
    for piece in pieces:
        fed += text(piece)
        got = feed(piece)
        first = first or (fed if got else "")
        events += got
    return events, first


def test_blocks_emitted_incrementally() -> None:
    raw = "Ответ: " + json.dumps(SAMPLE, ensure_ascii=False)
    parser = protocol.BlockStreamParser("json")
    events, first = _fed(parser.feed, _pieces(raw), str)
    assert [(ev.kind, ev.index, ev.text, ev.cites) for ev in events] == [
        ("block", 0, "A", ("E1",)),
        ("block", 1, "B", ()),
    ]
    assert '"B"' not in first  # первый блок выдан до прихода второго

    args = json.dumps({k: v for k, v in SAMPLE.items() if k != "action"}, ensure_ascii=False)
    parser = protocol.BlockStreamParser("tools")
    head = ChatChunk(tool_call_delta=ToolCall("c1", "function", FunctionCall("answer", "")))
    tail = [
        ChatChunk(tool_call_delta=ToolCall("", "function", FunctionCall("", piece)))
        for piece in _pieces(args)
    ]
    events, first = _fed(
        parser.feed_chunk, [head, *tail], lambda c: c.tool_call_delta.function.arguments
    )
    assert [(ev.kind, ev.text) for ev in events] == [("block", "A"), ("block", "B")]
    assert '"B"' not in first

    # не answer: одно reset и дальше тишина; поле action после blocks — блоки ждут его
    parser = protocol.BlockStreamParser("json")
    assert [e.kind for p in _pieces(json.dumps(ASK)) for e in parser.feed(p)] == ["reset"]
    parser = protocol.BlockStreamParser("tools")
    ask = ChatChunk(tool_call_delta=ToolCall("c1", "function", FunctionCall("ask_user", "{")))
    assert [e.kind for e in parser.feed_chunk(ask)] == ["reset"]
    late = json.dumps({"blocks": SAMPLE["blocks"], "action": "answer"})
    parser = protocol.BlockStreamParser("json")
    assert [e.text for p in _pieces(late) for e in parser.feed(p)] == ["A", "B"]


async def test_stream_result_equals_non_stream(
    db: tuple[sessionmaker[Session], ProjectId], tmp_path: Path, published: list[StreamEvent]
) -> None:
    results: list[TurnResult] = []
    spend = []
    for (factory, pid), stream in ((db, True), (_db(tmp_path, "b.db"), False)):
        res = await _turn(factory, pid, _adapter(READ_Q2, READY, ANSWER), cfg=_cfg(stream=stream))
        results.append(res)
        with transactional(factory) as s:
            spend.append(llm_spend.usage(s, pid, bucket="assist"))
    streamed, plain = results

    def shape(r: TurnResult) -> list[tuple[Any, ...]]:
        # ревизии evidence — ULID своей БД; сравнивается остальное
        return [
            (m.role, m.kind, m.body, None if m.kind == "evidence" else m.payload)
            for m in r.messages
        ]

    assert shape(streamed) == shape(plain)
    assert (streamed.stopped, streamed.tokens_in, streamed.tokens_out) == (
        plain.stopped, plain.tokens_in, plain.tokens_out,
    )  # fmt: skip
    assert spend[0] == spend[1] == llm_spend.Usage(3, 300, 60)
    final = as_json(streamed.messages[-1].payload)["blocks"]
    assert [(e.text, list(e.cites), e.confirmed) for e in published if e.kind == "block"] == [
        (b["text"], b["cites"], b["confirmed"]) for b in final
    ]  # поток показывает то же, что запишет итог: цитаты проверены, «не подтверждено» то же
    assert [b["confirmed"] for b in final] == [True, False, True]


async def test_hub_fanout_and_cleanup(db: tuple[sessionmaker[Session], ProjectId]) -> None:
    factory, pid = db
    ticket = await _turn(factory, pid, _adapter(READY, ANSWER), wait=False)
    assert isinstance(ticket, TurnTicket)
    key = (pid, ticket.turn_id)
    await asyncio.sleep(0)  # фоновый ход открыл концентратор первым шагом

    async def collect() -> list[StreamEvent]:
        async with streaming.subscribe(key) as sub:
            return [ev async for ev in sub]

    first, second = await asyncio.wait_for(asyncio.gather(collect(), collect()), 10)
    assert first == second
    assert [e.text for e in first if e.kind == "block"] == [
        b["text"] for b in as_json(ANSWER)["blocks"]
    ]
    assert streaming.subscribers(key) == 0
    assert key not in streaming._HUBS
    async with streaming.subscribe((pid, 10_000)) as sub:
        assert [ev async for ev in sub] == []

    # поздний подписчик получает уже выданное первым
    streaming.open(key)
    streaming.publish(key, StreamEvent("block", 0, "x"))
    late = asyncio.create_task(collect())
    await asyncio.sleep(0)
    streaming.close(key)
    assert [e.text for e in await late] == ["x"]


async def test_stream_falls_back_when_adapter_cannot(
    db: tuple[sessionmaker[Session], ProjectId], published: list[StreamEvent]
) -> None:
    factory, pid = db
    res = await _turn(factory, pid, _adapter(READY, ANSWER, streaming_ok=False))
    assert res.stopped == "answered"
    assert published == []
    adapter = _adapter(READY, ASK)
    res = await _turn(factory, pid, adapter, session_id=res.session_id)
    assert res.stopped == "clarify"
    assert adapter.calls[-1]["stream"] is True
    assert [e.kind for e in published] == ["reset"]


async def test_cancel_during_stream(
    db: tuple[sessionmaker[Session], ProjectId], monkeypatch: pytest.MonkeyPatch
) -> None:
    factory, pid = db

    def flag() -> None:
        with transactional(factory) as s:
            s.execute(update(AssistTurnModel).values(cancel_requested=True))

    async def cancel_then_answer() -> ChatResponse:
        await asyncio.to_thread(flag)
        return json_action(ANSWER)

    adapter = _adapter(READY, cancel_then_answer)
    yielded: list[ChatChunk] = []
    original = adapter.stream_chat

    async def counting(*a: Any, **kw: Any) -> AsyncIterator[ChatChunk]:
        async for c in original(*a, **kw):
            yielded.append(c)
            yield c

    monkeypatch.setattr(adapter, "stream_chat", counting)
    res = await _turn(factory, pid, adapter)
    assert res.stopped == "cancelled"
    assert len(yielded) == 1  # чтение остановлено на первом же чанке после флага
    with transactional(factory) as s:
        row = s.scalars(select(AssistTurnModel)).one()
        used = llm_spend.usage(s, pid, bucket="assist")
    assert used.calls == row.llm_calls == 2  # ready и оборванный поток
    assert row.tokens_in > 100  # поток учтён оценкой промпта, а не бесплатно
    assert (used.tokens_in, used.tokens_out) == (row.tokens_in, row.tokens_out)
