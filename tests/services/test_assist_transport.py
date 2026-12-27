"""ASI-021: транспорт tools — выбор, функции, разбор tool_calls, переключение на json."""

from __future__ import annotations

import json
from typing import Any

import pytest

from cod_doc.agent.adapters.base import AdapterCapabilities, ChatMessage, FunctionCall, ToolCall
from cod_doc.domain.entities import AssistMode
from cod_doc.services.assist_service import protocol as p
from tests._json import as_json
from tests._scripted_adapter import ScriptedAdapter

TOOLS = ("doc_get", "task_get")


def allowed(*actions: str, mode: AssistMode = AssistMode.GENERATE) -> p.Allowed:
    return p.Allowed(frozenset(actions), frozenset(TOOLS), frozenset({"doc_edit"}), mode)


def call(name: str, args: Any = None, cid: str = "c1") -> ToolCall:
    raw = args if isinstance(args, str) else json.dumps(args or {})
    return ToolCall(id=cid, type="function", function=FunctionCall(name=name, arguments=raw))


def reply(*calls: ToolCall, content: str | None = None) -> ChatMessage:
    return ChatMessage(content=content, tool_calls=list(calls) or None)


def test_select_transport() -> None:
    on = ScriptedAdapter([], capabilities=AdapterCapabilities(tool_use=True))
    off = ScriptedAdapter([], capabilities=AdapterCapabilities(tool_use=False))
    assert p.select_transport("anthropic/claude-sonnet-5.5", on) == "tools"
    assert p.select_transport("z-ai/glm-5.3-flash", on) == "json"
    assert p.select_transport("nobody/unknown", on) == "json"
    assert p.select_transport("anthropic/claude-sonnet-5.5", off) == "json"
    assert p.select_transport("anthropic/claude-sonnet-5.5", on, forced="json") == "json"


def test_function_defs_cover_allowed_actions() -> None:
    def names(a: p.Allowed) -> list[str]:
        out = [d["function"]["name"] for d in p.function_defs(a)]
        assert len(set(out)) == len(out)
        return out

    assert sorted(names(allowed("read", "ask", "ready"))) == sorted([*TOOLS, "ask_user", "ready"])
    assert sorted(names(allowed("ask", "propose", "answer"))) == ["answer", "ask_user", "propose"]
    assert sorted(names(allowed("ask", "answer", mode=AssistMode.DISCUSS))) == [
        "answer",
        "ask_user",
    ]
    answer = next(
        d for d in as_json(p.function_defs(allowed("answer"))) if d["function"]["name"] == "answer"
    )
    assert "action" not in answer["function"]["parameters"]["properties"]
    assert "action" not in answer["function"]["parameters"].get("required", [])


def test_parse_tool_calls_read() -> None:
    a = allowed("read")
    out = p.parse_tool_reply(
        reply(call("doc_get", {"doc_key": "a"}, "1"), call("task_get", {"task_id": "T"}, "2")), a
    )
    assert isinstance(out.action, p.Read)
    assert [c.tool for c in out.action.calls] == ["doc_get", "task_get"]
    many = p.parse_tool_reply(reply(*(call("doc_get", {}, str(i)) for i in range(5))), a)
    assert isinstance(many.action, p.Read)
    assert len(many.action.calls) == p.MAX_READ_CALLS
    assert many.dropped


def test_parse_tool_calls_service_actions() -> None:
    a = allowed("read", "ready", "ask", "propose", "answer")
    block = {"text": "t", "cites": ["E1"]}
    cases = {
        "answer": ({"blocks": [block]}, p.Answer),
        "ask_user": ({"ask": "?", "why": "w", "options": ["a", "b"]}, p.Ask),
        "propose": (
            {
                "proposals": [{"op": "doc_edit", "args": {}, "rationale": "r", "basis": ["E1"]}],
                "answer": [block],
            },
            p.Propose,
        ),
        "ready": ("", p.Ready),
    }
    for name, (args, cls) in cases.items():
        assert type(p.parse_tool_reply(reply(call(name, args)), a).action) is cls
    with pytest.raises(p.ActionParseError) as e:
        p.parse_tool_reply(reply(call("doc_get", {}), call("answer", {"blocks": [block]})), a)
    assert e.value.code == "ambiguous"
    assert e.value.transport_failure is True


def test_bad_arguments_json_and_unknown_function() -> None:
    a = allowed("read", "answer")
    with pytest.raises(p.ActionParseError) as e:
        p.parse_tool_reply(reply(call("answer", "{не json")), a)
    assert (e.value.code, e.value.transport_failure) == ("schema", True)
    with pytest.raises(p.ActionParseError) as e:
        p.parse_tool_reply(reply(call("nope", {})), a)
    assert (e.value.code, e.value.transport_failure) == ("unknown_tool", True)
    with pytest.raises(p.ActionParseError) as e:
        p.parse_tool_reply(reply(call("answer", {"blocks": []})), a)
    assert (e.value.code, e.value.transport_failure) == ("schema", True)


def test_text_without_tool_call_is_fallback_answer() -> None:
    out = p.parse_tool_reply(reply(content="Так [E3]."), allowed("answer"))
    assert isinstance(out.action, p.Answer)
    assert out.fallback_text is True
    assert out.action.blocks[0].cites == ["E3"]


def test_switch_to_json_after_two_failures() -> None:
    s = p.TransportState("tools")
    s.record_failure()
    assert str(s.protocol) == "tools"
    s.record_failure()
    assert str(s.protocol) == "json"
    t = p.TransportState("tools", failures=1)
    t.record_failure()
    assert t.protocol == "json"


def test_tool_result_messages_shape() -> None:
    msg = reply(call("doc_get", {"doc_key": "a"}, "1"), call("task_get", {}, "2"))
    out = p.tool_result_messages(msg, [("1", "r1"), ("2", "r2")])
    assert out[0]["role"] == "assistant"
    assert [c["id"] for c in out[0]["tool_calls"]] == ["1", "2"]
    assert out[1:] == [
        {"role": "tool", "tool_call_id": "1", "content": "r1"},
        {"role": "tool", "tool_call_id": "2", "content": "r2"},
    ]


def test_every_function_def_matches_chat_completions_shape() -> None:
    from cod_doc.agent.tool_defs import TOOL_DEFINITIONS

    ref = TOOL_DEFINITIONS[0]
    every = ("read", "ask", "ready", "answer", "propose")
    defs = p.function_defs(allowed(*every))
    assert len(defs) > len(TOOLS)
    for d in defs:
        assert set(d) == set(ref) and d["type"] == "function"
        assert set(d["function"]) == set(ref["function"])
        assert d["function"]["name"] and d["function"]["description"]
        assert d["function"]["parameters"]["type"] == "object"
