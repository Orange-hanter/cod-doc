"""ASI-082: llm_gateway.stream — маска, учёт расхода по финальному чанку, таймаут между чанками."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.agent.adapters.base import AdapterCapabilities, ChatChunk, ChatUsage
from cod_doc.services import llm_gateway as gw
from cod_doc.services import llm_privacy
from cod_doc.services.llm_spend import Usage
from tests import _scripted_adapter as sa
from tests._json import as_json

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

STREAMING = AdapterCapabilities(json_mode=True, streaming=True)
SECRET = "ghp_" + "a" * 36
_MSG = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _clean_mandatory() -> None:
    gw._REASONING_MANDATORY.clear()


class _Raw:
    """Адаптер из готовых прогонов: элемент — чанк, исключение или пауза (float, секунды)."""

    name = "raw"
    capabilities = STREAMING

    def __init__(self, *runs: list[Any]) -> None:
        self.runs = list(runs)
        self.opened = 0

    async def chat(self, *_a: Any, **_kw: Any) -> Any:
        raise AssertionError("потоковый вызов не должен звать chat")

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        model: str,
        max_tokens: int,
        temperature: float | None = None,
        reasoning: Any = None,
    ) -> AsyncIterator[ChatChunk]:
        self.opened += 1
        for item in self.runs.pop(0):
            if isinstance(item, BaseException):
                raise item
            if isinstance(item, float):
                await asyncio.sleep(item)
                continue
            yield item

    def estimate_tokens(self, text: str) -> int:
        return len(text) // 4

    def cost_estimate(self, input_tokens: int, output_tokens: int, *, model: str) -> Decimal:
        return Decimal(0)


def _ctx(spent: list[Usage], timeout_s: float = 90.0, retries: int = 1) -> gw.GatewayContext:
    return gw.GatewayContext(
        policy=llm_privacy.load_policy(None),
        spend=spent.append,
        timeout_s=timeout_s,
        retry_on_timeout=retries,
    )


async def _stream(
    ad: Any, ctx: gw.GatewayContext, messages: list[dict[str, Any]] = _MSG
) -> tuple[gw.LLMReply, list[ChatChunk]]:
    seen: list[ChatChunk] = []

    async def on_chunk(chunk: ChatChunk) -> None:
        seen.append(chunk)

    reply = await gw.stream(ad, ctx, as_json(messages), model="m", max_tokens=50, on_chunk=on_chunk)
    return reply, seen


async def test_stream_masks_and_records_spend() -> None:
    ad = sa.ScriptedAdapter([sa.text("ответ готов", usage=(40, 7))], capabilities=STREAMING)
    spent: list[Usage] = []
    msgs = [{"role": "user", "content": f"token {SECRET}"}]
    reply, seen = await _stream(ad, _ctx(spent), msgs)
    assert ad.calls[0]["stream"] is True
    assert SECRET not in ad.calls[0]["messages"][0]["content"]
    assert (reply.masked, reply.message.content) == (1, "ответ готов")
    assert len(seen) > 2  # текст пришёл несколькими чанками
    assert spent == [Usage(1, 40, 7)]
    assert (reply.tokens_in, reply.tokens_out) == (40, 7)

    estimated = ChatChunk(finish_reason="stop", usage=ChatUsage(12, 3, 15), usage_estimated=True)
    spent.clear()
    await _stream(_Raw([ChatChunk(content_delta="ok"), estimated]), _ctx(spent))
    assert spent == [Usage(1, 12, 3)]

    spent.clear()  # адаптер не прислал usage вовсе: оценка шлюза, не бесплатный вызов
    await _stream(
        _Raw([ChatChunk(content_delta="x" * 40), ChatChunk(finish_reason="stop")]), _ctx(spent)
    )
    assert len(spent) == 1
    assert spent[0].tokens_out == 10
    assert spent[0].tokens_in > 0


async def test_stream_timeout_and_no_retry_after_first_chunk() -> None:
    first = ChatChunk(content_delta="начало ответа")
    ok = [first, ChatChunk(finish_reason="stop", usage=ChatUsage(5, 2, 7))]
    spent: list[Usage] = []
    ad = _Raw([0.5, *ok], ok)  # тишина до первого чанка — повтор
    reply, _ = await _stream(ad, _ctx(spent, timeout_s=0.05))
    assert (ad.opened, reply.message.content) == (2, "начало ответа")
    assert spent == [Usage(1, 5, 2)]

    spent.clear()
    ad = _Raw([first, 0.5, *ok], ok)  # тишина после первого чанка — ошибка без повтора
    with pytest.raises(gw.LLMCallError) as ei:
        await _stream(ad, _ctx(spent, timeout_s=0.05, retries=2))
    assert ei.value.code == "timeout"
    assert ad.opened == 1
    assert len(spent) == 1  # оборванный поток учтён оценкой
    assert spent[0].tokens_in > 0

    spent.clear()
    ad = _Raw([sa.raise_reasoning_mandatory()], ok)  # 400 до первого чанка — фолбэк рассуждений
    reply, _ = await _stream(ad, _ctx(spent))
    assert (ad.opened, reply.reasoning) == (2, "minimal")

    ad = _Raw([first, sa.raise_status(500)], ok)  # ошибка после первого чанка — без повтора
    with pytest.raises(gw.LLMCallError) as ei:
        await _stream(ad, _ctx(spent))
    assert (ei.value.code, ad.opened) == ("upstream", 1)
