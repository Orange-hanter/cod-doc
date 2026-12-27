"""ASI-008: `ai_text.call_lite` идёт через `llm_gateway` (маска, фолбэк рассуждений, ошибки)."""

from __future__ import annotations

import pytest

from cod_doc.agent.adapters.base import ChatMessage
from cod_doc.config import Config
from cod_doc.services import ai_text, llm_gateway
from tests import _scripted_adapter as sa
from tests._json import as_json

_AWS = "AKIA" + "A" * 16


@pytest.fixture(autouse=True)
def _clean_mandatory() -> None:
    llm_gateway._REASONING_MANDATORY.clear()


def _cfg() -> Config:
    return Config(llm_adapter="scripted", model="test/model")


def test_call_lite_masks_prompt() -> None:
    with sa.scripted_registered(sa.ScriptedAdapter([sa.text("ok")])) as ad:
        reply = ai_text.call_lite(f"ключ {_AWS} тут", _cfg(), max_tokens=50)

    sent = ad.calls[0]["messages"][0]["content"]
    assert _AWS not in sent
    assert "[masked:aws_access_key]" in sent
    assert reply.text == "ok"
    assert (ad.calls[0]["reasoning"], ad.calls[0]["max_tokens"]) == ("off", 50)


def test_call_lite_keeps_reasoning_fallback() -> None:
    steps = [sa.raise_reasoning_mandatory(), sa.text('{"ok": true}', usage=(11, 3))]
    with sa.scripted_registered(sa.ScriptedAdapter(as_json(steps))) as ad:
        reply = ai_text.call_lite("prompt", _cfg(), max_tokens=200)

    assert reply == ai_text.LiteReply(text='{"ok": true}', tokens_in=11, tokens_out=3)
    assert [c["reasoning"] for c in ad.calls] == ["off", "minimal"]


def test_call_lite_errors_stay_ai_backend_error() -> None:
    with (
        sa.scripted_registered(sa.ScriptedAdapter([sa.raise_status(401, "invalid key")])),
        pytest.raises(ai_text.AIBackendError, match=r"LLM call failed: .*401"),
    ):
        ai_text.call_lite("prompt", _cfg())

    with pytest.raises(ai_text.AIBackendError, match="LLM backend not configured"):
        ai_text.call_lite("prompt", Config(api_key="", model="m"))


def test_call_lite_empty_answer_names_the_finish_reason() -> None:
    empty = sa._response(ChatMessage(content="", tool_calls=None), "content_filter", (5, 0))
    with (
        sa.scripted_registered(sa.ScriptedAdapter([empty])),
        pytest.raises(ai_text.AIBackendError, match="content_filter"),
    ):
        ai_text.call_lite("prompt", _cfg())


def test_call_lite_budget_spent_on_reasoning_is_named_as_such() -> None:
    """Пустой ответ из-за рассуждений нельзя показывать как «пустой ответ»."""
    cut = sa._response(ChatMessage(content="", tool_calls=None), "length", (5, 1500))
    with (
        sa.scripted_registered(sa.ScriptedAdapter([cut])),
        pytest.raises(ai_text.AIBackendError, match="рассуждения"),
    ):
        ai_text.call_lite("prompt", _cfg(), max_tokens=1500)
