"""PCA-300/301/302: LLMAdapter Protocol + adapters + registry."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from cod_doc.agent.adapters.base import (
    AdapterCapabilities,
    ChatMessage,
    LLMAdapter,
)
from cod_doc.agent.adapters.mock import MockAdapter
from cod_doc.agent.adapters.registry import (
    get_adapter,
    list_adapters,
    register_adapter,
)

# --------------------------------------------------------------------------- #
# Helpers                                                                       #
# --------------------------------------------------------------------------- #


def run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


# --------------------------------------------------------------------------- #
# ChatMessage.model_dump                                                        #
# --------------------------------------------------------------------------- #


class TestChatMessageModelDump:
    def test_text_only(self) -> None:
        msg = ChatMessage(content="hello", tool_calls=None)
        d = msg.model_dump()
        assert d["content"] == "hello"
        assert "tool_calls" not in d  # excluded when None + exclude_none=True

    def test_tool_calls_serialised(self) -> None:
        from cod_doc.agent.adapters.base import FunctionCall, ToolCall

        tc = ToolCall(
            id="c1", type="function", function=FunctionCall(name="foo", arguments='{"x":1}')
        )
        msg = ChatMessage(content=None, tool_calls=[tc])
        d = msg.model_dump()
        assert d["tool_calls"][0]["id"] == "c1"
        assert d["tool_calls"][0]["function"]["name"] == "foo"
        assert "content" not in d  # excluded when None

    def test_exclude_none_false_includes_none_fields(self) -> None:
        msg = ChatMessage(content=None, tool_calls=None)
        d = msg.model_dump(exclude_none=False)
        assert "content" in d
        assert "tool_calls" in d


# --------------------------------------------------------------------------- #
# MockAdapter                                                                   #
# --------------------------------------------------------------------------- #


class TestMockAdapter:
    def test_text_response_helper(self) -> None:
        r = MockAdapter.text_response("hi there")
        assert r.choices[0].message.content == "hi there"
        assert r.choices[0].message.tool_calls is None
        assert r.choices[0].finish_reason == "stop"

    def test_tool_call_response_helper(self) -> None:
        r = MockAdapter.tool_call_response("task_complete", {"project": "x", "task_id": "T1"})
        tc = r.choices[0].message.tool_calls[0]
        assert tc.function.name == "task_complete"
        args = json.loads(tc.function.arguments)
        assert args["task_id"] == "T1"
        assert r.choices[0].finish_reason == "tool_calls"

    def test_queue_consumed_in_order(self) -> None:
        adapter = MockAdapter(
            responses=[
                MockAdapter.text_response("first"),
                MockAdapter.text_response("second"),
            ]
        )
        r1 = run(adapter.chat([], [], model="m", max_tokens=100))
        r2 = run(adapter.chat([], [], model="m", max_tokens=100))
        assert r1.choices[0].message.content == "first"
        assert r2.choices[0].message.content == "second"

    def test_empty_queue_returns_default(self) -> None:
        adapter = MockAdapter()
        r = run(adapter.chat([], [], model="m", max_tokens=100))
        assert r.choices[0].message.content == "Task complete."

    def test_calls_recorded(self) -> None:
        adapter = MockAdapter()
        run(adapter.chat([{"role": "user", "content": "go"}], [], model="x", max_tokens=10))
        assert len(adapter.calls) == 1
        assert adapter.calls[0]["model"] == "x"

    def test_cost_estimate_is_zero(self) -> None:
        adapter = MockAdapter()
        assert adapter.cost_estimate(100, 50, model="any") == Decimal(0)

    def test_estimate_tokens(self) -> None:
        adapter = MockAdapter()
        assert adapter.estimate_tokens("1234") == 1

    def test_satisfies_protocol(self) -> None:
        adapter = MockAdapter()
        assert isinstance(adapter, LLMAdapter)

    def test_capabilities(self) -> None:
        assert MockAdapter.capabilities.tool_use is True
        assert MockAdapter.capabilities.parallel_tool_calls is True
        # PCA-924: MockAdapter advertises streaming for tests of stream_chat.
        assert MockAdapter.capabilities.streaming is True

    def test_stream_chat_yields_chunks(self) -> None:
        # PCA-924
        from cod_doc.agent.adapters.base import ChatChunk, supports_streaming

        adapter = MockAdapter([MockAdapter.text_response("ABCDEFGHIJK")])
        assert supports_streaming(adapter)

        async def collect() -> list[ChatChunk]:
            out = []
            async for c in adapter.stream_chat([], [], model="m", max_tokens=100):
                out.append(c)
            return out

        chunks = run(collect())
        text = "".join(c.content_delta or "" for c in chunks)
        assert text == "ABCDEFGHIJK"
        assert chunks[-1].finish_reason == "stop"

    def test_stream_chat_tool_call(self) -> None:
        # PCA-924
        from cod_doc.agent.adapters.base import ChatChunk

        adapter = MockAdapter(
            [
                MockAdapter.tool_call_response("read_file", {"path": "x.md"}, call_id="c1"),
            ]
        )

        async def collect() -> list[ChatChunk]:
            out = []
            async for c in adapter.stream_chat([], [], model="m", max_tokens=100):
                out.append(c)
            return out

        chunks = run(collect())
        # Expect: 1 tool_call chunk + 1 finish chunk.
        assert chunks[0].tool_call_delta is not None
        assert chunks[0].tool_call_delta.function.name == "read_file"
        assert chunks[-1].finish_reason == "tool_calls"


# --------------------------------------------------------------------------- #
# AdapterCapabilities                                                           #
# --------------------------------------------------------------------------- #


class TestAdapterCapabilities:
    def test_defaults(self) -> None:
        caps = AdapterCapabilities()
        assert caps.tool_use is True
        assert caps.streaming is False
        assert caps.vision is False

    def test_custom(self) -> None:
        caps = AdapterCapabilities(streaming=True, vision=True)
        assert caps.streaming is True


# --------------------------------------------------------------------------- #
# Registry                                                                      #
# --------------------------------------------------------------------------- #


class TestRegistry:
    def test_built_in_adapters_registered(self) -> None:
        names = list_adapters()
        assert "openai_compat" in names
        assert "anthropic" in names
        assert "mock" in names

    def test_get_mock_adapter(self) -> None:
        from unittest.mock import MagicMock

        config = MagicMock()
        config.llm_adapter = "mock"
        adapter = get_adapter("mock", config)
        assert adapter.name == "mock"

    def test_get_unknown_raises_key_error(self) -> None:
        from unittest.mock import MagicMock

        config = MagicMock()
        with pytest.raises(KeyError, match="no_such_adapter"):
            get_adapter("no_such_adapter", config)

    def test_register_and_retrieve_custom(self) -> None:
        from unittest.mock import MagicMock

        config = MagicMock()
        register_adapter("test_custom", lambda _cfg: MockAdapter())
        adapter = get_adapter("test_custom", config)
        assert adapter.name == "mock"
        # cleanup
        from cod_doc.agent.adapters import registry

        del registry._REGISTRY["test_custom"]


# --------------------------------------------------------------------------- #
# Anthropic format converters (unit, no SDK call)                              #
# --------------------------------------------------------------------------- #


class TestAnthropicFormatConversion:
    def test_to_anthropic_tools(self) -> None:
        from cod_doc.agent.adapters.anthropic import _to_anthropic_tools

        oai_tools = [
            {
                "type": "function",
                "function": {
                    "name": "task_complete",
                    "description": "Mark task done",
                    "parameters": {"type": "object", "properties": {"task_id": {"type": "string"}}},
                },
            }
        ]
        result = _to_anthropic_tools(oai_tools)
        assert result[0]["name"] == "task_complete"
        assert result[0]["input_schema"]["type"] == "object"
        assert "description" in result[0]

    def test_to_anthropic_messages_skips_system(self) -> None:
        from cod_doc.agent.adapters.anthropic import _to_anthropic_messages

        msgs = [
            {"role": "system", "content": "be helpful"},
            {"role": "user", "content": "hi"},
        ]
        out = _to_anthropic_messages(msgs)
        assert len(out) == 1
        assert out[0]["role"] == "user"
        assert out[0]["content"] == "hi"

    def test_to_anthropic_messages_converts_tool_result(self) -> None:
        from cod_doc.agent.adapters.anthropic import _to_anthropic_messages

        msgs = [{"role": "tool", "tool_call_id": "c1", "content": '{"ok":true}'}]
        out = _to_anthropic_messages(msgs)
        assert out[0]["role"] == "user"
        assert out[0]["content"][0]["type"] == "tool_result"
        assert out[0]["content"][0]["tool_use_id"] == "c1"

    def test_to_anthropic_messages_converts_assistant_tool_calls(self) -> None:
        from cod_doc.agent.adapters.anthropic import _to_anthropic_messages

        msgs = [
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "fn", "arguments": '{"x":1}'},
                    }
                ],
            }
        ]
        out = _to_anthropic_messages(msgs)
        assert out[0]["content"][0]["type"] == "tool_use"
        assert out[0]["content"][0]["name"] == "fn"
        assert out[0]["content"][0]["input"] == {"x": 1}

    def test_from_anthropic_text_block(self) -> None:
        from unittest.mock import MagicMock

        from cod_doc.agent.adapters.anthropic import _from_anthropic

        block = MagicMock()
        block.type = "text"
        block.text = "hello world"

        raw = MagicMock()
        raw.content = [block]
        raw.stop_reason = "end_turn"
        raw.usage.input_tokens = 10
        raw.usage.output_tokens = 5
        raw.model = "claude-test"

        resp = _from_anthropic(raw)
        assert resp.choices[0].message.content == "hello world"
        assert resp.choices[0].message.tool_calls is None
        assert resp.choices[0].finish_reason == "stop"

    def test_from_anthropic_tool_use_block(self) -> None:
        from unittest.mock import MagicMock

        from cod_doc.agent.adapters.anthropic import _from_anthropic

        block = MagicMock()
        block.type = "tool_use"
        block.id = "call_abc"
        block.name = "task_complete"
        block.input = {"project": "p", "task_id": "T1"}

        raw = MagicMock()
        raw.content = [block]
        raw.stop_reason = "tool_use"
        raw.usage.input_tokens = 20
        raw.usage.output_tokens = 10
        raw.model = "claude-test"

        resp = _from_anthropic(raw)
        assert resp.choices[0].finish_reason == "tool_calls"
        tc = resp.choices[0].message.tool_calls[0]
        assert tc.id == "call_abc"
        assert tc.function.name == "task_complete"
        assert json.loads(tc.function.arguments)["task_id"] == "T1"


# --------------------------------------------------------------------------- #
# Orchestrator DI (smoke)                                                       #
# --------------------------------------------------------------------------- #


class TestOrchestratorAdapterDI:
    def test_orchestrator_accepts_adapter_kwarg(self) -> None:
        """Orchestrator.__init__ wires adapter attribute when passed."""
        from unittest.mock import MagicMock, patch

        mock_project = MagicMock()
        mock_config = MagicMock()
        mock_config.api_key = ""
        mock_config.base_url = ""
        mock_config.chroma_path = "/tmp/chroma"
        mock_config.embedding_backend = "local"
        mock_config.embedding_model = "all-MiniLM-L6-v2"
        mock_config.llm_adapter = "mock"

        adapter = MockAdapter()
        with patch("cod_doc.agent.orchestrator.ToolExecutor"):
            from cod_doc.agent.orchestrator import Orchestrator

            orch = Orchestrator(mock_project, mock_config, adapter=adapter)

        assert orch.adapter is adapter
        assert orch.adapter.name == "mock"

    def test_orchestrator_picks_mock_from_config(self) -> None:
        """get_adapter_from_config selects 'mock' when config.llm_adapter='mock'."""
        from unittest.mock import MagicMock, patch

        mock_config = MagicMock()
        mock_config.llm_adapter = "mock"

        with patch("cod_doc.agent.orchestrator.ToolExecutor"):
            from cod_doc.agent.adapters.registry import get_adapter_from_config

            adapter = get_adapter_from_config(mock_config)

        assert adapter.name == "mock"


# --------------------------------------------------------------------------- #
# ASI-004: reasoning / response_format / вызов без тулов                        #
# --------------------------------------------------------------------------- #


def _openai_adapter_with_fake_client():  # type: ignore[no-untyped-def]

    from cod_doc.agent.adapters.openai_compat import OpenAICompatAdapter

    captured: dict[str, object] = {}

    async def create(**kwargs):  # type: ignore[no-untyped-def]
        captured.clear()
        captured.update(kwargs)
        msg = SimpleNamespace(content="ok", tool_calls=None, role="assistant")
        ch = SimpleNamespace(message=msg, finish_reason="stop", index=0)
        return SimpleNamespace(choices=[ch], usage=None, model="m")

    adapter = OpenAICompatAdapter(api_key="k", base_url="http://localhost:1")
    adapter._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    return adapter, captured


def test_openai_compat_omits_tools_when_empty() -> None:
    adapter, captured = _openai_adapter_with_fake_client()
    run(adapter.chat([], [], model="m", max_tokens=10))
    assert "tools" not in captured
    assert "tool_choice" not in captured
    run(adapter.chat([], [{"type": "function"}], model="m", max_tokens=10))
    assert captured["tools"] == [{"type": "function"}]
    assert captured["tool_choice"] == "auto"


def test_openai_compat_reasoning_off_and_minimal() -> None:
    adapter, captured = _openai_adapter_with_fake_client()
    run(adapter.chat([], [], model="m", max_tokens=10, reasoning="off"))
    assert captured["extra_body"] == {"reasoning": {"enabled": False}}
    run(adapter.chat([], [], model="m", max_tokens=10, reasoning="minimal"))
    assert captured["extra_body"] == {"reasoning": {"effort": "minimal"}}
    run(adapter.chat([], [], model="m", max_tokens=10, reasoning=None))
    assert "extra_body" not in captured


def test_openai_compat_reasoning_effort_levels() -> None:
    adapter, captured = _openai_adapter_with_fake_client()
    for effort in ("low", "medium", "high"):
        run(adapter.chat([], [], model="m", max_tokens=10, reasoning=effort))
        assert captured["extra_body"] == {"reasoning": {"effort": effort}}


def test_openai_compat_response_format_json() -> None:
    adapter, captured = _openai_adapter_with_fake_client()
    run(adapter.chat([], [], model="m", max_tokens=10, response_format="json"))
    assert captured["response_format"] == {"type": "json_object"}
    run(adapter.chat([], [], model="m", max_tokens=10, response_format=None))
    assert "response_format" not in captured


def test_mock_adapter_records_reasoning() -> None:
    adapter = MockAdapter()
    run(adapter.chat([], [], model="m", max_tokens=10, reasoning="off", response_format="json"))
    assert adapter.calls[-1]["reasoning"] == "off"
    assert adapter.calls[-1]["response_format"] == "json"


def test_anthropic_adapter_accepts_reasoning_kwarg() -> None:

    pytest.importorskip("anthropic")
    from cod_doc.agent.adapters.anthropic import AnthropicAdapter

    captured: dict[str, object] = {}

    async def create(**kwargs):  # type: ignore[no-untyped-def]
        captured.update(kwargs)
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text="hi")],
            stop_reason="end_turn",
            usage=SimpleNamespace(input_tokens=1, output_tokens=1),
            model="m",
        )

    adapter = AnthropicAdapter(api_key="k")
    adapter._client = SimpleNamespace(messages=SimpleNamespace(create=create))
    run(adapter.chat([], [], model="m", max_tokens=10, reasoning="off", response_format="json"))
    assert "reasoning" not in captured
    assert "response_format" not in captured
    assert "extra_body" not in captured


def test_bad_request_keeps_status_and_text() -> None:
    import httpx
    from openai import APIStatusError

    from cod_doc.agent.retry import LLMError, with_retry

    req = httpx.Request("POST", "http://x/v1/chat/completions")
    resp = httpx.Response(400, request=req)

    async def boom() -> None:
        raise APIStatusError("Reasoning is mandatory for this model", response=resp, body=None)

    with pytest.raises(LLMError) as ei:
        run(with_retry(boom))
    assert ei.value.status_code == 400
    assert "Reasoning is mandatory" in str(ei.value)


# --------------------------------------------------------------------------- #
# ASI-081: stream_chat у OpenAICompatAdapter                                     #
# --------------------------------------------------------------------------- #

_FIXTURES = Path(__file__).parent / "fixtures"


def _recorded(name: str) -> list[SimpleNamespace]:
    lines = (_FIXTURES / name).read_text(encoding="utf-8").splitlines()
    return [json.loads(line, object_hook=lambda d: SimpleNamespace(**d)) for line in lines]


class _FakeStream:
    """Асинхронный итератор чанков SDK; ``fail_after`` — исключение после всех чанков."""

    def __init__(self, chunks: list[SimpleNamespace], fail_after: Exception | None = None):
        self._chunks = list(chunks)
        self._fail = fail_after

    def __aiter__(self) -> _FakeStream:
        return self

    async def __anext__(self) -> SimpleNamespace:
        if self._chunks:
            return self._chunks.pop(0)
        if self._fail is not None:
            raise self._fail
        raise StopAsyncIteration


def _status_error(status: int, message: str = "upstream"):  # type: ignore[no-untyped-def]
    import httpx
    from openai import APIStatusError

    req = httpx.Request("POST", "http://x/v1/chat/completions")
    return APIStatusError(message, response=httpx.Response(status, request=req), body=None)


def _streaming_adapter(*replies: object):  # type: ignore[no-untyped-def]
    """Адаптер с поддельным клиентом: ответ на вызов — исключение или ``_FakeStream``."""
    from cod_doc.agent.adapters.openai_compat import OpenAICompatAdapter

    calls: list[dict[str, object]] = []
    queue = list(replies)

    async def create(**kwargs):  # type: ignore[no-untyped-def]
        calls.append(kwargs)
        reply = queue.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    adapter = OpenAICompatAdapter(api_key="k", base_url="http://localhost:1")
    adapter._client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    return adapter, calls


def _collect(adapter, **kw):  # type: ignore[no-untyped-def]
    async def go():  # type: ignore[no-untyped-def]
        messages = [{"role": "user", "content": "q"}]
        return [c async for c in adapter.stream_chat(messages, [], model="m", max_tokens=50, **kw)]

    return run(go())


def test_openai_stream_text_from_recorded_fixture() -> None:
    adapter, calls = _streaming_adapter(_FakeStream(_recorded("openai_stream_text.jsonl")))
    chunks = _collect(adapter)
    assert calls[0]["stream"] is True
    assert calls[0]["stream_options"] == {"include_usage": True}
    deltas = [c.content_delta for c in chunks if c.content_delta]
    assert "".join(deltas) == "Решение принято в ADR-007 [E1]."
    assert len(deltas) == 3  # поле reasoning в поток не идёт
    last = chunks[-1]
    assert last.finish_reason == "stop"
    assert last.usage is not None
    assert (last.usage.prompt_tokens, last.usage.completion_tokens) == (412, 9)
    assert last.usage_estimated is False


def test_openai_stream_tool_call_arguments_are_fragmented() -> None:
    from cod_doc.agent.adapters.base import accumulate_chunks

    adapter, _ = _streaming_adapter(_FakeStream(_recorded("openai_stream_tool_call.jsonl")))
    chunks = _collect(adapter)
    deltas = [(c.tool_call_index, c.tool_call_delta) for c in chunks if c.tool_call_delta]
    first = deltas[0][1]
    assert (first.id, first.function.name) == ("call_0", "answer")
    assert len(deltas) > 1
    assert all(not d.id and not d.function.name for _, d in deltas[1:])
    args = "".join(d.function.arguments for i, d in deltas if i == 0)
    assert json.loads(args) == {"blocks": [{"text": "Решено [E1].", "cites": ["E1"]}]}
    assert chunks[-1].finish_reason == "tool_calls"
    response = accumulate_chunks(chunks)
    tc = response.choices[0].message.tool_calls
    assert tc is not None
    assert (tc[0].id, tc[0].function.name, tc[0].function.arguments) == ("call_0", "answer", args)
    assert response.choices[0].finish_reason == "tool_calls"
    assert (response.usage.prompt_tokens, response.usage.completion_tokens) == (530, 24)


def test_openai_stream_without_usage_estimates() -> None:
    recorded = [c for c in _recorded("openai_stream_text.jsonl") if c.choices]
    adapter, _ = _streaming_adapter(_FakeStream(recorded))
    last = _collect(adapter)[-1]
    assert last.usage_estimated is True
    assert last.usage is not None
    out = adapter.estimate_tokens("Решение принято в ADR-007 [E1].")
    assert last.usage.completion_tokens == out > 0
    assert last.usage.prompt_tokens > 0
    assert last.usage.total_tokens == last.usage.prompt_tokens + out


def test_openai_stream_options_rejected_falls_back() -> None:
    rejected = _status_error(400, "Unrecognized request argument supplied: stream_options")
    adapter, calls = _streaming_adapter(
        rejected,
        _FakeStream(_recorded("openai_stream_text.jsonl")),
        _FakeStream(_recorded("openai_stream_text.jsonl")),
    )
    assert "".join(c.content_delta or "" for c in _collect(adapter)).startswith("Решение")
    assert [("stream_options" in c) for c in calls] == [True, False]
    _collect(adapter)  # отказ запомнен: следующий вызов не тратит запрос на параметр
    assert "stream_options" not in calls[2]


def test_stream_error_before_first_chunk_is_retried_after_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cod_doc.agent import retry
    from cod_doc.agent.retry import LLMError

    async def no_sleep(_s: float) -> None:
        return None

    monkeypatch.setattr(retry.asyncio, "sleep", no_sleep)
    adapter, calls = _streaming_adapter(
        _status_error(500), _FakeStream(_recorded("openai_stream_text.jsonl"))
    )
    assert _collect(adapter)[-1].finish_reason == "stop"
    assert len(calls) == 2

    head = _recorded("openai_stream_text.jsonl")[:3]
    adapter, calls = _streaming_adapter(
        _FakeStream(head, fail_after=_status_error(500)),
        _FakeStream(_recorded("openai_stream_text.jsonl")),
    )
    with pytest.raises(LLMError) as ei:
        _collect(adapter)
    assert ei.value.status_code == 500
    assert len(calls) == 1


def test_capabilities_streaming_true() -> None:
    from cod_doc.agent.adapters.base import supports_streaming
    from cod_doc.agent.adapters.openai_compat import OpenAICompatAdapter

    adapter = OpenAICompatAdapter(api_key="k", base_url="http://localhost:1")
    assert adapter.capabilities.streaming is True
    assert supports_streaming(adapter)
    mock = MockAdapter([MockAdapter.tool_call_response("answer", {"blocks": []}, call_id="c1")])
    chunks = _collect(mock)
    assert chunks[0].tool_call_delta is not None
    assert chunks[0].tool_call_index == 0
    assert chunks[-1].usage is not None
    assert chunks[-1].usage.total_tokens == 30
