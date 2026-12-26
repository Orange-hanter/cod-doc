"""LLMAdapter Protocol + neutral response types (PCA-300, proposal 10).

The orchestrator uses these types so it is fully decoupled from any
specific LLM SDK. Each adapter converts FROM its native SDK format TO
these types.

Design choice: the neutral format mirrors the OpenAI response structure
(it is already the de-facto standard via `openai-compat`). This means
the `openai_compat` adapter is a trivial pass-through; the `anthropic`
adapter converts Anthropic's response INTO this format.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterable
    from decimal import Decimal

    from openai.types.chat import (
        ChatCompletionAssistantMessageParam,
        ChatCompletionMessageParam,
        ChatCompletionToolParam,
    )

# Нейтральный формат сообщений и схем тулов — OpenAI-совместимый (см. докстринг модуля).
type MessageParam = ChatCompletionMessageParam
type ToolParam = ChatCompletionToolParam

# --------------------------------------------------------------------------- #
# Neutral response types                                                        #
# --------------------------------------------------------------------------- #


@dataclass
class FunctionCall:
    name: str
    arguments: str  # JSON string


@dataclass
class ToolCall:
    id: str
    type: Literal["function"]
    function: FunctionCall


@dataclass
class ChatMessage:
    content: str | None = None
    tool_calls: list[ToolCall] | None = None
    role: Literal["assistant"] = "assistant"

    def model_dump(self, *, exclude_none: bool = True) -> ChatCompletionAssistantMessageParam:
        """Serialise to a dict compatible with the OpenAI messages list."""
        d: ChatCompletionAssistantMessageParam = {"role": self.role}
        if self.content is not None or not exclude_none:
            d["content"] = self.content
        if self.tool_calls:
            d["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": tc.type,
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in self.tool_calls
            ]
        elif not exclude_none:
            # SDK не разрешает None, а exclude_none=False ключ всё же показывает.
            d["tool_calls"] = None  # type: ignore[typeddict-item]
        return d


@dataclass
class ChatChoice:
    message: ChatMessage
    finish_reason: str = "stop"
    index: int = 0


@dataclass
class ChatUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0


@dataclass
class ChatResponse:
    choices: list[ChatChoice]
    usage: ChatUsage = field(default_factory=ChatUsage)
    model: str = ""


# PCA-924: streaming chunk type — emitted by adapter.stream_chat() during
# incremental decoding of an LLM response. ``content_delta`` carries the
# new text fragment; ``finish_reason`` is set on the final chunk only.
# ASI-081: ``tool_call_delta`` is a fragment of call ``tool_call_index``: id/name are
# set in the call's first chunk, ``function.arguments`` is the next piece of the
# arguments string. ``usage`` comes in the last chunk only.
@dataclass
class ChatChunk:
    content_delta: str | None = None
    tool_call_delta: ToolCall | None = None
    tool_call_index: int = 0
    finish_reason: str | None = None  # "stop" | "tool_calls" | "length" | None
    usage: ChatUsage | None = None
    usage_estimated: bool = False


def accumulate_chunks(chunks: Iterable[ChatChunk]) -> ChatResponse:
    """Свернуть поток в ChatResponse: текст, вызовы по индексу, usage (ASI-081)."""
    text: list[str] = []
    calls: dict[int, ToolCall] = {}
    finish, usage = "stop", ChatUsage()
    for c in chunks:
        text.append(c.content_delta or "")
        if (d := c.tool_call_delta) is not None:
            tc = calls.setdefault(c.tool_call_index, ToolCall("", "function", FunctionCall("", "")))
            tc.id = tc.id or d.id
            tc.function.name = tc.function.name or d.function.name
            tc.function.arguments += d.function.arguments
        finish = c.finish_reason or finish
        usage = c.usage or usage
    message = ChatMessage(
        content="".join(text) or None, tool_calls=[calls[i] for i in sorted(calls)] or None
    )
    return ChatResponse(choices=[ChatChoice(message, finish)], usage=usage)


# --------------------------------------------------------------------------- #
# Capabilities                                                                  #
# --------------------------------------------------------------------------- #


@dataclass
class AdapterCapabilities:
    tool_use: bool = True
    streaming: bool = False
    json_mode: bool = False
    vision: bool = False
    parallel_tool_calls: bool = False


# ASI-004: "off" — рассуждения выключены; "minimal" — наименьшее усилие
# (для моделей, где выключить нельзя: 400 «Reasoning is mandatory»);
# "low" / "medium" / "high" — усилие рассуждений (OpenRouter reasoning.effort).
Reasoning = Literal["off", "minimal", "low", "medium", "high"]

# --------------------------------------------------------------------------- #
# Protocol                                                                      #
# --------------------------------------------------------------------------- #


@runtime_checkable
class LLMAdapter(Protocol):
    """Backend-agnostic interface for a chat-completion provider.

    Implement this protocol and register in :mod:`.registry` to add a
    new LLM backend without touching the orchestrator.
    """

    name: str
    capabilities: AdapterCapabilities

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
        """Single-shot (non-streaming) chat completion."""
        ...

    def estimate_tokens(self, text: str) -> int:
        """Rough token count — used for budget checks."""
        ...

    def cost_estimate(self, input_tokens: int, output_tokens: int, *, model: str) -> Decimal:
        """Estimated cost in USD (may be zero if unknown)."""
        ...


class StreamingAdapter(LLMAdapter, Protocol):
    """Адаптер с ``stream_chat`` (PCA-924); наличие проверяет ``supports_streaming``."""

    def stream_chat(
        self,
        messages: list[MessageParam],
        tools: list[ToolParam],
        *,
        model: str,
        max_tokens: int,
        temperature: float | None = None,
        reasoning: Reasoning | None = None,
    ) -> AsyncGenerator[ChatChunk]: ...


def supports_streaming(adapter: LLMAdapter) -> bool:
    """PCA-924: True iff the adapter implements stream_chat() (and advertises it)."""
    return getattr(adapter.capabilities, "streaming", False) and hasattr(adapter, "stream_chat")
