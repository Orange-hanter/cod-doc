"""ASI-006: llm_gateway — маска, таймаут, фолбэк рассуждений, учёт расхода."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.agent.retry import LLMError
from cod_doc.config import Config
from cod_doc.services import llm_gateway as gw
from cod_doc.services import llm_privacy, request_identity
from cod_doc.services.llm_spend import Usage
from tests import _scripted_adapter as sa
from tests._json import as_json

if TYPE_CHECKING:
    from collections.abc import Callable

    from cod_doc.agent.adapters.base import ChatResponse

_MSG: list[Any] = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _clean_mandatory() -> None:
    gw._REASONING_MANDATORY.clear()


def _ctx(
    spend: Callable[[Usage], None] | None = None, timeout_s: float = 90.0
) -> gw.GatewayContext:
    return gw.GatewayContext(policy=llm_privacy.load_policy(None), spend=spend, timeout_s=timeout_s)


async def test_secret_never_reaches_adapter() -> None:
    ad = sa.ScriptedAdapter([sa.text("ok")])
    msgs = [{"role": "user", "content": "token ghp_" + "a" * 36 + "\nDB_PASSWORD=hunter2hunter2"}]
    reply = await gw.chat(ad, _ctx(), as_json(msgs), model="m", max_tokens=50)
    sent = ad.calls[0]["messages"][0]["content"]
    assert "ghp_" + "a" * 36 not in sent
    assert "hunter2hunter2" not in sent
    assert reply.masked == 2


async def test_reasoning_mandatory_falls_back_to_minimal() -> None:
    ad = sa.ScriptedAdapter([sa.raise_reasoning_mandatory(), sa.text("a"), sa.text("b")])
    reply = await gw.chat(ad, _ctx(), _MSG, model="m", max_tokens=50)
    assert reply.message.content == "a"
    assert [c["reasoning"] for c in ad.calls] == ["off", "minimal"]
    await gw.chat(ad, _ctx(), _MSG, model="m", max_tokens=50)
    assert ad.calls[2]["reasoning"] == "minimal"


async def test_other_400_is_not_retried() -> None:
    ad = sa.ScriptedAdapter([LLMError("bad schema", retryable=False, status_code=400)])
    with pytest.raises(gw.LLMCallError) as ei:
        await gw.chat(ad, _ctx(), _MSG, model="m", max_tokens=50)
    assert ei.value.code == "bad_request"
    assert ei.value.retryable is False
    assert len(ad.calls) == 1


async def test_timeout_retries_once_then_fails() -> None:
    release = asyncio.Event()
    ad = sa.ScriptedAdapter([sa.hang(release, sa.text("x")), sa.hang(release, sa.text("x"))])
    with pytest.raises(gw.LLMCallError) as ei:
        await gw.chat(ad, _ctx(timeout_s=0.05), _MSG, model="m", max_tokens=50)
    assert ei.value.code == "timeout"
    assert ei.value.retryable is True
    assert len(ad.calls) == 2


async def test_spend_recorded_only_for_answered_call() -> None:
    got: list[Usage] = []
    release = asyncio.Event()
    ad = sa.ScriptedAdapter([sa.hang(release, sa.text("x")), sa.text("ok", usage=(7, 3))])
    await gw.chat(ad, _ctx(spend=got.append, timeout_s=0.05), _MSG, model="m", max_tokens=50)
    assert got == [Usage(1, 7, 3)]


def test_unconfigured_llm_raises_unavailable() -> None:
    with pytest.raises(gw.LLMUnavailableError):
        gw.adapter_from_config(Config(api_key=""))


def test_chat_sync_works_inside_running_loop() -> None:
    ident = request_identity.Identity(
        actor_uid="a", handle="h", kind="human", token_label="t", authors=MappingProxyType({})
    )
    seen: list[object] = []

    async def _probe() -> ChatResponse:
        seen.append(request_identity.current())
        return sa.text("ok")

    def run() -> gw.LLMReply:
        ad = sa.ScriptedAdapter([_probe])
        return gw.chat_sync(ad, _ctx(), _MSG, model="m", max_tokens=5)

    with request_identity.bind(ident):
        assert run().message.content == "ok"

        async def inner() -> gw.LLMReply:
            return run()

        assert asyncio.run(inner()).message.content == "ok"
    assert seen == [ident, ident]


async def test_tools_omitted_passes_empty_list_and_json_format() -> None:
    ad = sa.ScriptedAdapter([sa.text("{}")])
    await gw.chat(ad, _ctx(), _MSG, model="m", max_tokens=50, tools=None, json=True)
    assert ad.calls[0]["tools"] == []
    assert ad.calls[0]["response_format"] == "json"


def test_import_does_not_load_openai() -> None:
    code = "import sys, cod_doc.services.llm_gateway\nprint('openai' in sys.modules)\n"
    proc = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False"


async def test_old_signature_adapter_is_called_without_new_kwargs() -> None:
    """Ревью #322: внешний адаптер со старой сигнатурой chat() не получает reasoning/response_format."""
    inner = sa.ScriptedAdapter([sa.text("ok")])

    class OldAdapter:
        name = "old"
        capabilities = inner.capabilities

        async def chat(
            self,
            messages: list[Any],
            tools: list[Any],
            *,
            model: str,
            max_tokens: int,
            temperature: float | None = None,
        ) -> ChatResponse:
            return await inner.chat(
                messages, tools, model=model, max_tokens=max_tokens, temperature=temperature
            )

        def estimate_tokens(self, text: str) -> int:
            return inner.estimate_tokens(text)

        def cost_estimate(self, input_tokens: int, output_tokens: int, *, model: str) -> object:
            return inner.cost_estimate(input_tokens, output_tokens, model=model)

    reply = await gw.chat(OldAdapter(), _ctx(), _MSG, model="m", max_tokens=10, json=True)  # type: ignore[arg-type]
    assert reply.message.content == "ok"


async def test_empty_choices_is_call_error() -> None:
    """Ревью #322: ответ без choices — LLMCallError(code='empty'), а не IndexError."""
    from cod_doc.agent.adapters.base import ChatResponse, ChatUsage

    class Empty(sa.ScriptedAdapter):
        async def chat(self, *_a: object, **_k: object) -> ChatResponse:
            return ChatResponse(choices=[], usage=ChatUsage(prompt_tokens=3, completion_tokens=0))

    spent: list[Usage] = []
    with pytest.raises(gw.LLMCallError) as ei:
        await gw.chat(Empty([]), _ctx(spent.append), _MSG, model="m", max_tokens=10)
    assert ei.value.code == "empty"
    assert spent == [Usage(1, 3, 0)]


async def test_json_on_adapter_without_json_mode_is_refused() -> None:
    """Ревью #322: адаптер без JSON-режима не получает молча json=True."""
    from cod_doc.agent.adapters.base import AdapterCapabilities

    ad = sa.ScriptedAdapter([sa.text("ok")], capabilities=AdapterCapabilities(json_mode=False))
    with pytest.raises(gw.LLMCallError) as ei:
        await gw.chat(ad, _ctx(), _MSG, model="m", max_tokens=10, json=True)
    assert ei.value.code == "unsupported"
    assert ad.calls == []


async def test_adapter_own_timeout_is_not_reported_as_gateway_deadline() -> None:
    """Ревью #322: TimeoutError из адаптера — не «не ответила за N с»."""

    class Slow(sa.ScriptedAdapter):
        async def chat(self, *_a: object, **_k: object) -> ChatResponse:
            raise TimeoutError("read timeout")

    with pytest.raises(gw.LLMCallError) as ei:
        await gw.chat(Slow([]), _ctx(timeout_s=90.0), _MSG, model="m", max_tokens=10)
    assert ei.value.code == "timeout"
    assert "таймаут соединения" in str(ei.value)
    assert "90" not in str(ei.value)
