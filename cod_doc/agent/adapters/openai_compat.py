"""openai_compat adapter — wraps AsyncOpenAI (PCA-301, proposal 10).

This is the default adapter; it preserves the exact existing behavior
by delegating to `openai.AsyncOpenAI`. The `chat()` method returns a
:class:`ChatResponse` built from the OpenAI SDK response object, which
the orchestrator then consumes through the neutral types.

Works with any OpenAI-compatible endpoint: OpenRouter, vLLM, LM Studio,
llama-cpp-python, etc.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

from cod_doc.agent.adapters.base import (
    AdapterCapabilities,
    ChatChoice,
    ChatChunk,
    ChatMessage,
    ChatResponse,
    ChatUsage,
    FunctionCall,
    Reasoning,
    ToolCall,
)
from cod_doc.agent.retry import LLMError, with_retry

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator

    from openai.types.chat import ChatCompletion, ChatCompletionStreamOptionsParam
    from openai.types.chat.chat_completion_chunk import ChoiceDelta
    from openai.types.shared_params import ResponseFormatJSONObject

    from cod_doc.agent.adapters.base import MessageParam, ToolParam
    from cod_doc.domain.json_types import JsonObject


class _Request(TypedDict):
    """Аргументы ``chat.completions.create``, которые мы передаём."""

    model: str
    messages: list[MessageParam]
    max_tokens: int
    tools: NotRequired[list[ToolParam]]
    tool_choice: NotRequired[Literal["auto"]]
    temperature: NotRequired[float]
    extra_body: NotRequired[JsonObject]
    response_format: NotRequired[ResponseFormatJSONObject]
    stream_options: NotRequired[ChatCompletionStreamOptionsParam]


_HTTP_BAD_REQUEST = 400


class OpenAICompatAdapter:
    """OpenAI-compatible adapter (OpenRouter / vLLM / llama.cpp / etc.).

    This is the default adapter and preserves the exact existing
    orchestrator behavior — no behavioral change at all for users who
    don't configure a different adapter.
    """

    name: str = "openai_compat"
    capabilities: AdapterCapabilities = AdapterCapabilities(
        tool_use=True,
        streaming=True,
        json_mode=True,
        vision=False,
        parallel_tool_calls=False,
    )

    def __init__(self, *, api_key: str, base_url: str, **_ignored: object) -> None:
        from openai import AsyncOpenAI

        self._client = AsyncOpenAI(
            api_key=api_key,
            base_url=base_url,
            default_headers={
                "HTTP-Referer": "https://github.com/cod-doc",
                "X-Title": "COD-DOC Orchestrator",
            },
        )
        # ASI-081: False — провайдер отклонил stream_options (usage в потоке тогда оценивается).
        self._stream_usage = True

    async def chat(
        self,
        messages: list[MessageParam],
        tools: list[ToolParam],
        *,
        model: str,
        max_tokens: int,
        temperature: float | None = None,
        reasoning: Reasoning | None = None,
        response_format: Literal["json"] | None = None,
    ) -> ChatResponse:
        """Call the OpenAI-compatible chat endpoint and normalise the response."""
        kwargs = _request(messages, tools, model, max_tokens, temperature, reasoning)
        if response_format == "json":
            kwargs["response_format"] = {"type": "json_object"}

        raw = await with_retry(lambda: self._client.chat.completions.create(**kwargs))
        return _from_openai(raw)

    async def stream_chat(
        self,
        messages: list[MessageParam],
        tools: list[ToolParam],
        *,
        model: str,
        max_tokens: int,
        temperature: float | None = None,
        reasoning: Reasoning | None = None,
    ) -> AsyncGenerator[ChatChunk]:
        """ASI-081: поток чанков; повтор (``with_retry``) — только при открытии потока.

        Последний чанк несёт ``finish_reason`` и ``usage``; провайдер без usage —
        оценка ``estimate_tokens`` с ``usage_estimated=True``. Поле рассуждений
        (``delta.reasoning``) в поток не идёт.
        """
        kwargs = _request(messages, tools, model, max_tokens, temperature, reasoning)
        if self._stream_usage:
            kwargs["stream_options"] = {"include_usage": True}
        try:
            stream = await with_retry(
                lambda: self._client.chat.completions.create(**kwargs, stream=True)
            )
        except LLMError as exc:
            if exc.status_code != _HTTP_BAD_REQUEST or "stream_options" not in str(exc):
                raise
            self._stream_usage = False  # провайдер параметра не знает: не тратить запрос впредь
            kwargs.pop("stream_options")
            stream = await with_retry(
                lambda: self._client.chat.completions.create(**kwargs, stream=True)
            )
        out: list[str] = []
        finish, usage = "stop", None
        try:
            async for raw in stream:
                if raw_usage := getattr(raw, "usage", None):
                    usage = ChatUsage(
                        prompt_tokens=raw_usage.prompt_tokens or 0,
                        completion_tokens=raw_usage.completion_tokens or 0,
                        total_tokens=raw_usage.total_tokens or 0,
                    )
                for ch in raw.choices or ():
                    finish = ch.finish_reason or finish
                    for chunk in _chunks(ch.delta):
                        out.append(chunk.content_delta or "")
                        if chunk.tool_call_delta is not None:
                            out.append(chunk.tool_call_delta.function.arguments)
                        yield chunk
        except Exception as exc:  # после первого чанка не повторяем: часть ответа уже отдана
            raise LLMError.from_openai(exc) from exc
        if usage is None:
            tokens_in = self.estimate_tokens(json.dumps(messages, ensure_ascii=False))
            tokens_out = self.estimate_tokens("".join(out))
            yield ChatChunk(
                finish_reason=finish,
                usage=ChatUsage(tokens_in, tokens_out, tokens_in + tokens_out),
                usage_estimated=True,
            )
        else:
            yield ChatChunk(finish_reason=finish, usage=usage)

    def estimate_tokens(self, text: str) -> int:
        return len(text) // 4

    def cost_estimate(self, input_tokens: int, output_tokens: int, *, model: str) -> Decimal:
        """PCA-925: Estimate USD cost from a static pricing table.

        Falls back to ``Decimal(0)`` for unknown models.  The table is
        manually maintained — see ``_PRICING_USD_PER_MTOK`` below.
        Prices represent USD per 1 million tokens.
        """
        rates = _PRICING_USD_PER_MTOK.get(model)
        if rates is None:
            # Strip provider prefix (e.g. "anthropic/claude-3-5-sonnet" → "claude-3-5-sonnet")
            stripped = model.rsplit("/", 1)[-1]
            rates = _PRICING_USD_PER_MTOK.get(stripped)
        if rates is None:
            return Decimal(0)
        in_rate, out_rate = rates
        per_mtok = Decimal(1_000_000)
        return (Decimal(input_tokens) * in_rate / per_mtok) + (
            Decimal(output_tokens) * out_rate / per_mtok
        )


# PCA-925: USD per 1M tokens (input, output). Manually maintained snapshot
# of OpenRouter / OpenAI / Anthropic pricing.  Update as needed.
_PRICING_USD_PER_MTOK: dict[str, tuple[Decimal, Decimal]] = {
    # OpenRouter routes
    "anthropic/claude-sonnet-4-6": (Decimal("3.00"), Decimal("15.00")),
    "anthropic/claude-sonnet-5.5": (Decimal("2.00"), Decimal("10.00")),
    "anthropic/claude-opus-4": (Decimal("15.00"), Decimal("75.00")),
    "anthropic/claude-opus-5.5": (Decimal("4.00"), Decimal("20.00")),
    "anthropic/claude-haiku-4.5": (Decimal("1.00"), Decimal("5.00")),
    "z-ai/glm-5.3-flash": (Decimal("0.15"), Decimal("0.50")),
    "~deepseek/deepseek-flash-latest": (Decimal("0.30"), Decimal("1.20")),
    "deepseek/deepseek-v4.1-flash": (Decimal("0.30"), Decimal("1.20")),
    "~openai/gpt-luna-latest": (Decimal("0.10"), Decimal("0.50")),
    "openai/gpt-6-luna": (Decimal("0.10"), Decimal("0.50")),
    "anthropic/claude-3-5-sonnet": (Decimal("3.00"), Decimal("15.00")),
    "anthropic/claude-3-5-haiku": (Decimal("0.80"), Decimal("4.00")),
    "openai/gpt-4o": (Decimal("2.50"), Decimal("10.00")),
    "openai/gpt-4o-mini": (Decimal("0.15"), Decimal("0.60")),
    "openai/o1": (Decimal("15.00"), Decimal("60.00")),
    "google/gemini-2.0-flash": (Decimal("0.10"), Decimal("0.40")),
    "google/gemini-pro": (Decimal("1.25"), Decimal("5.00")),
    # Bare model names (no provider prefix)
    "claude-sonnet-4-6": (Decimal("3.00"), Decimal("15.00")),
    "claude-3-5-sonnet": (Decimal("3.00"), Decimal("15.00")),
    "gpt-4o": (Decimal("2.50"), Decimal("10.00")),
    "gpt-4o-mini": (Decimal("0.15"), Decimal("0.60")),
}


def _from_openai(raw: ChatCompletion) -> ChatResponse:
    """Convert an OpenAI SDK response to the neutral ChatResponse."""
    choices: list[ChatChoice] = []
    for ch in raw.choices:
        msg = ch.message
        tool_calls: list[ToolCall] | None = None
        if msg.tool_calls:
            tool_calls = [
                ToolCall(
                    id=tc.id,
                    type=tc.type,
                    function=FunctionCall(
                        name=tc.function.name,
                        arguments=tc.function.arguments,
                    ),
                )
                for tc in msg.tool_calls
                # Кастомные тулы мы не объявляем: у такого вызова нет ``function``.
                if tc.type != "custom"
            ]
        choices.append(
            ChatChoice(
                message=ChatMessage(
                    content=msg.content,
                    tool_calls=tool_calls,
                    role=msg.role,
                ),
                # совместимые провайдеры присылают null вопреки типу SDK
                finish_reason=ch.finish_reason or "stop",  # type: ignore[unreachable]
                index=ch.index,
            )
        )
    usage = ChatUsage()
    if raw.usage:
        usage = ChatUsage(
            prompt_tokens=raw.usage.prompt_tokens or 0,
            completion_tokens=raw.usage.completion_tokens or 0,
            total_tokens=raw.usage.total_tokens or 0,
        )
    return ChatResponse(choices=choices, usage=usage, model=raw.model or "")


def _request(
    messages: list[MessageParam],
    tools: list[ToolParam],
    model: str,
    max_tokens: int,
    temperature: float | None,
    reasoning: Reasoning | None,
) -> _Request:
    kwargs: _Request = {"model": model, "messages": messages, "max_tokens": max_tokens}
    # OpenAI отклоняет `tools: []` — для вызова без тулов ключи опускаем.
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = "auto"
    if temperature is not None:
        kwargs["temperature"] = temperature
    # У reasoning-модели `max_tokens` — общий бюджет вывода: рассуждения
    # тратят его до первого токена ответа (см. services/ai_text.call_lite).
    # Ключ нестандартный; незнакомые поля тела совместимые серверы игнорируют.
    if reasoning == "off":
        kwargs["extra_body"] = {"reasoning": {"enabled": False}}
    elif reasoning is not None:
        kwargs["extra_body"] = {"reasoning": {"effort": reasoning}}
    return kwargs


def _chunks(delta: ChoiceDelta) -> Iterator[ChatChunk]:
    """Дельта чанка SDK → нейтральные чанки: текст, затем фрагменты вызовов."""
    if content := getattr(delta, "content", None):
        yield ChatChunk(content_delta=content)
    for tc in getattr(delta, "tool_calls", None) or ():
        fn = tc.function
        yield ChatChunk(
            tool_call_delta=ToolCall(
                id=tc.id or "",
                type="function",
                function=FunctionCall(name=fn.name or "", arguments=fn.arguments or ""),
            ),
            tool_call_index=tc.index,
        )
