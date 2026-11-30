"""ASI-020: схема действия ассистента, разбор json-ответа, права и починка."""

from __future__ import annotations

import json
from typing import Any

import pytest

from cod_doc.domain.entities import AssistMode
from cod_doc.services.assist_service import protocol as p

BLOCK = {"text": "Факт.", "cites": ["E1"]}
VALID: dict[str, dict[str, Any]] = {
    "read": {"action": "read", "calls": [{"tool": "doc_get", "args": {"doc_key": "a"}}]},
    "ready": {"action": "ready"},
    "ask": {"action": "ask", "ask": "Что?", "why": "Нужно.", "options": ["а", "б"]},
    "propose": {
        "action": "propose",
        "proposals": [{"op": "doc_edit", "args": {}, "rationale": "r", "basis": ["E1"]}],
        "answer": [BLOCK],
    },
    "answer": {"action": "answer", "blocks": [BLOCK]},
}
CLASSES = {"read": p.Read, "ready": p.Ready, "ask": p.Ask, "propose": p.Propose, "answer": p.Answer}


def allowed(
    actions: tuple[str, ...] = p.ACTION_NAMES,
    *,
    tools: tuple[str, ...] = ("doc_get", "task_get"),
    ops: tuple[str, ...] = ("doc_edit",),
    mode: AssistMode = AssistMode.GENERATE,
) -> p.Allowed:
    return p.Allowed(frozenset(actions), frozenset(tools), frozenset(ops), mode)


@pytest.mark.parametrize("name", p.ACTION_NAMES)
def test_parse_valid_actions(name: str) -> None:
    out = p.parse_json_reply(json.dumps(VALID[name]), allowed())
    assert type(out.action) is CLASSES[name]
    assert out.fallback_text is False


def test_parse_json_wrapped_in_text_and_fence() -> None:
    raw = json.dumps(VALID["answer"], ensure_ascii=False)
    for text in (f"Вот ответ: {raw} — готово", f"```json\n{raw}\n```", f'x {{"a": "}}"}} {raw}'):
        assert isinstance(p.parse_json_reply(text, allowed()).action, p.Answer)
    two = f"{json.dumps(VALID['ready'])} и {raw}"
    with pytest.raises(p.ActionParseError) as e:
        p.parse_json_reply(two, allowed())
    assert e.value.code == "ambiguous"


def test_plain_text_becomes_unconfirmed_answer() -> None:
    out = p.parse_json_reply("Это так [E2] и вот так [E5].", allowed())
    assert isinstance(out.action, p.Answer)
    assert out.fallback_text is True
    assert len(out.action.blocks) == 1
    assert out.action.blocks[0].cites == ["E2", "E5"]
    with pytest.raises(p.ActionParseError) as e:
        p.parse_json_reply("текст", allowed(("ask",)))
    assert e.value.code == "no_json"


def _with(name: str, **patch: Any) -> dict[str, Any]:
    return {**VALID[name], **patch}


@pytest.mark.parametrize(
    ("obj", "needle"),
    [
        ({"action": "dance"}, "action"),
        (_with("ask", options=["а"]), "options"),
        (_with("ask", options=list("абвгд")), "options"),
        (_with("read", calls=[{"tool": "doc_get", "args": {}}] * 5), "calls"),
        (
            _with(
                "propose",
                proposals=[{"op": "doc_edit", "args": {}, "rationale": "r", "basis": []}],
            ),
            "basis",
        ),
        (_with("ready", extra=1), "extra"),
    ],
)
def test_schema_violations_give_repair_text(obj: dict[str, Any], needle: str) -> None:
    with pytest.raises(p.ActionParseError) as e:
        p.parse_json_reply(json.dumps(obj), allowed())
    assert e.value.code == "schema"
    assert needle in e.value.repair_text
    assert len(e.value.repair_text) <= 600
    assert any("а" <= ch <= "я" for ch in e.value.repair_text.lower())
    assert p.repair_message(e.value)["role"] == "user"


def test_allowed_actions_filter() -> None:
    a = allowed(("ask", "answer"))
    with pytest.raises(p.ActionParseError) as e:
        p.parse_json_reply(json.dumps(VALID["propose"]), a)
    assert e.value.code == "not_allowed"
    assert "ask" in e.value.repair_text
    assert "answer" in e.value.repair_text
    assert '"ready"' not in e.value.repair_text
    with pytest.raises(p.ActionParseError) as e:  # шаг чтения ответил сам: подсказка ready
        p.parse_json_reply(json.dumps(VALID["answer"]), allowed(("read", "ask", "ready")))
    assert '{"action":"ready"}' in e.value.repair_text
    bad = _with("read", calls=[{"tool": "ctx_search", "args": {}}])
    with pytest.raises(p.ActionParseError) as e:
        p.parse_json_reply(json.dumps(bad), allowed())
    assert e.value.code == "unknown_tool"


def test_propose_op_must_be_allowed() -> None:
    with pytest.raises(p.ActionParseError) as e:
        p.parse_json_reply(json.dumps(VALID["propose"]), allowed(ops=("task_create", "doc_add")))
    assert e.value.code == "op_not_allowed"
    assert "task_create" in e.value.repair_text
    assert "doc_add" in e.value.repair_text


def test_remarks_only_in_check_mode() -> None:
    remark = {"severity": "warn", "text": "t", "cites": ["E1"]}
    raw = json.dumps(_with("answer", remarks=[remark]))
    out = p.parse_json_reply(raw, allowed(mode=AssistMode.DISCUSS))
    assert isinstance(out.action, p.Answer)
    assert out.action.remarks == []
    assert out.dropped
    kept = p.parse_json_reply(raw, allowed(mode=AssistMode.CHECK))
    assert isinstance(kept.action, p.Answer)
    assert len(kept.action.remarks) == 1
    assert kept.dropped == ()
