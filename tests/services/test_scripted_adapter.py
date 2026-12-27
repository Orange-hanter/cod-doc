"""ASI-081: ScriptedAdapter.stream_chat — фрагменты заданного размера и задержка между чанками."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from cod_doc.agent.adapters.base import AdapterCapabilities, accumulate_chunks, supports_streaming
from tests._json import as_json
from tests._scripted_adapter import ScriptedAdapter, text, tool_call

if TYPE_CHECKING:
    from cod_doc.agent.adapters.base import ChatChunk

STREAMING = AdapterCapabilities(json_mode=True, streaming=True)


async def _chunks(adapter: ScriptedAdapter) -> list[ChatChunk]:
    return [c async for c in adapter.stream_chat([], [], model="m", max_tokens=10)]


async def test_stream_fragments() -> None:
    args = {"blocks": [{"text": "Решено.", "cites": []}]}
    adapter = ScriptedAdapter(
        [text("abcdefghij", usage=(7, 3)), tool_call("answer", args, call_id="c1")],
        capabilities=STREAMING,
        chunk_chars=4,
        delay_ms=20,
    )
    assert supports_streaming(adapter)
    started = time.monotonic()
    chunks = await _chunks(adapter)
    assert [c.content_delta for c in chunks[:-1]] == ["abcd", "efgh", "ij"]
    assert time.monotonic() - started >= 0.04  # две паузы между тремя фрагментами
    last = chunks[-1]
    assert (last.finish_reason, last.usage and last.usage.prompt_tokens) == ("stop", 7)
    assert adapter.calls[0]["stream"] is True

    calls = await _chunks(adapter)
    deltas = [c.tool_call_delta for c in calls if c.tool_call_delta is not None]
    assert (deltas[0].id, deltas[0].function.name, deltas[0].function.arguments) == (
        "c1",
        "answer",
        "",
    )
    assert all(len(d.function.arguments) <= 4 and not d.id for d in deltas[1:])
    whole = accumulate_chunks(calls).choices[0]
    assert whole.finish_reason == "tool_calls"
    assert whole.message.tool_calls is not None
    assert (
        whole.message.tool_calls[0].function.arguments
        == as_json(tool_call("answer", args).choices[0].message.tool_calls)[0].function.arguments
    )
