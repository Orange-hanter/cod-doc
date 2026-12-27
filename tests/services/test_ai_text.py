"""COD-067: ai_text.improve_text — guards + backend integration."""

from __future__ import annotations

import pytest

from cod_doc.agent.adapters.base import ChatMessage
from cod_doc.config import Config
from cod_doc.services import ai_text
from tests import _scripted_adapter as sa


def _cfg() -> Config:
    return Config(llm_adapter="scripted", model="test/model")


def test_raises_when_api_key_missing() -> None:
    with pytest.raises(ai_text.AIBackendError, match="API key"):
        ai_text.improve_text("some text", "make formal", cfg=Config(api_key="", model="m"))


def test_raises_on_empty_text() -> None:
    with pytest.raises(ai_text.AIBackendError, match="empty"):
        ai_text.improve_text("   ", "make formal", cfg=_cfg())


def test_sends_intent_and_text_and_returns_content() -> None:
    steps = [sa.text("Improved text.", usage=(11, 3)), sa.text("Again.")]
    with sa.scripted_registered(sa.ScriptedAdapter(steps)) as ad:
        out = ai_text.improve_text_traced("Original.", "be concise", cfg=_cfg())
        # Empty intent falls back to "(default)"
        ai_text.improve_text("Original.", "", cfg=_cfg())

    assert (out.text, out.model) == ("Improved text.", "test/model")
    assert (out.input_tokens, out.output_tokens) == (11, 3)
    user_msg = ad.calls[0]["messages"][1]["content"]
    assert "Intent: be concise" in user_msg
    assert "Original." in user_msg
    assert "Intent: (default)" in ad.calls[1]["messages"][1]["content"]


def test_wraps_backend_exception_in_aibackend_error() -> None:
    with (
        sa.scripted_registered(sa.ScriptedAdapter([sa.raise_status(502, "network down")])),
        pytest.raises(ai_text.AIBackendError, match="network down"),
    ):
        ai_text.improve_text("Some text.", "", cfg=_cfg())


def test_raises_when_completion_is_empty() -> None:
    blank = sa._response(ChatMessage(content="   ", tool_calls=None), "stop", (5, 0))
    with (
        sa.scripted_registered(sa.ScriptedAdapter([blank])),
        pytest.raises(ai_text.AIBackendError, match="пустой ответ"),
    ):
        ai_text.improve_text("Some text.", "", cfg=_cfg())
