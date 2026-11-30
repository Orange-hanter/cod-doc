"""ASI-005: ScriptedAdapter — сценарный LLM-адаптер для тестов."""

from __future__ import annotations

import asyncio
import json

import pytest

from cod_doc.agent.adapters.base import AdapterCapabilities, LLMAdapter
from cod_doc.agent.adapters.registry import get_adapter, list_adapters
from cod_doc.agent.retry import LLMError
from tests._scripted_adapter import (
    ScriptedAdapter,
    hang,
    json_action,
    raise_reasoning_mandatory,
    raise_status,
    scripted_registered,
    text,
    tool_call,
)


def run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


def _chat(adapter: ScriptedAdapter, **kw):  # type: ignore[no-untyped-def]
    return adapter.chat(kw.pop("messages", []), kw.pop("tools", []), model="m", max_tokens=10, **kw)


def test_steps_are_consumed_in_order() -> None:
    adapter = ScriptedAdapter([text("hi"), tool_call("foo", {"a": 1}), json_action({"x": 1})])
    r1 = run(_chat(adapter))
    r2 = run(_chat(adapter))
    r3 = run(_chat(adapter))
    assert r1.choices[0].message.content == "hi"
    tc = r2.choices[0].message.tool_calls[0]
    assert tc.function.name == "foo"
    assert json.loads(tc.function.arguments) == {"a": 1}
    assert json.loads(r3.choices[0].message.content) == {"x": 1}
    assert adapter.remaining == 0
    with pytest.raises(AssertionError, match="сценарий исчерпан"):
        run(_chat(adapter))


def test_json_action_wrap() -> None:
    prose = run(_chat(ScriptedAdapter([json_action({"x": 1}, wrap="prose")])))
    fence = run(_chat(ScriptedAdapter([json_action({"x": 1}, wrap="fence")])))
    assert prose.choices[0].message.content != '{"x": 1}'
    assert '{"x": 1}' in prose.choices[0].message.content
    assert fence.choices[0].message.content.startswith("```json")


def test_error_steps() -> None:
    adapter = ScriptedAdapter([raise_reasoning_mandatory(), raise_status(500)])
    with pytest.raises(LLMError) as e1:
        run(_chat(adapter))
    assert e1.value.status_code == 400
    assert "Reasoning is mandatory" in str(e1.value)
    with pytest.raises(LLMError) as e2:
        run(_chat(adapter))
    assert e2.value.retryable is True
    assert e2.value.status_code == 500


def test_hang_step_blocks_until_released() -> None:
    async def scenario() -> None:
        release = asyncio.Event()
        adapter = ScriptedAdapter([hang(release, text("late"))])
        task = asyncio.ensure_future(_chat(adapter))
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(task), 0.05)
        release.set()
        resp = await task
        assert resp.choices[0].message.content == "late"

    run(scenario())


def test_usage_is_reported() -> None:
    adapter = ScriptedAdapter([text("x", usage=(1200, 80))])
    usage = run(_chat(adapter)).usage
    assert usage.prompt_tokens == 1200
    assert usage.completion_tokens == 80
    assert usage.total_tokens == 1280


def test_calls_journal_is_deep_copied() -> None:
    adapter = ScriptedAdapter([text("x")])
    messages = [{"role": "user", "content": "secret"}]
    tools = [{"type": "function"}]
    run(_chat(adapter, messages=messages, tools=tools, reasoning="off", response_format="json"))
    messages[0]["content"] = "changed"
    tools.clear()
    call = adapter.calls[0]
    assert call["messages"] == [{"role": "user", "content": "secret"}]
    assert call["tools"] == [{"type": "function"}]
    assert (call["model"], call["max_tokens"]) == ("m", 10)
    assert call["reasoning"] == "off"
    assert call["response_format"] == "json"


def test_satisfies_llm_adapter_protocol() -> None:
    caps = AdapterCapabilities(json_mode=True)
    adapter = ScriptedAdapter([], name="n", capabilities=caps)
    assert isinstance(adapter, LLMAdapter)
    assert adapter.name == "n"
    assert adapter.capabilities is caps
    assert adapter.estimate_tokens("12345678") == 2


def test_register_as_named_adapter() -> None:
    adapter = ScriptedAdapter([])
    with scripted_registered(adapter) as a:
        assert a is adapter
        assert get_adapter("scripted", None) is adapter  # type: ignore[arg-type]
    assert "scripted" not in list_adapters()
