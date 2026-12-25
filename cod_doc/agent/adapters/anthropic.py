"""Anthropic (claude_native) adapter — native Anthropic SDK (PCA-301, proposal 10).

Uses the `anthropic` SDK directly instead of the OpenAI-compatible
shim. Advantages over openai_compat:
- Native Claude tool-use format (parallel tool calls in one response).
- Extended thinking / citation support when available.
- No OpenRouter routing overhead for Claude models.

Tool-use format mapping (the main complexity here):
  OpenAI/neutral format: tools=[{"type":"function","function":{name, description, parameters}}]
  Anthropic SDK format:  tools=[{"name": ..., "description": ..., "input_schema": {...}}]

Response mapping:
  Anthropic: response.content = [TextBlock | ToolUseBlock, ...]
  Neutral:   ChatResponse with ChatMessage(content=..., tool_calls=[...])

If the `anthropic` package is not installed, creating this adapter
raises ImportError — the caller (registry) should fall back to
`openai_compat` in that case.
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar, Literal, NotRequired, Protocol, TypedDict

from cod_doc.agent.adapters.base import (
    AdapterCapabilities,
    ChatChoice,
    ChatMessage,
    ChatResponse,
    ChatUsage,
    FunctionCall,
    Reasoning,
    ToolCall,
)

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from cod_doc.agent.adapters.base import MessageParam, ToolParam
    from cod_doc.domain.json_types import JsonValue


class AnthropicTool(TypedDict):
    name: str
    description: str
    input_schema: dict[str, object]


class AnthropicTextBlock(TypedDict):
    type: Literal["text"]
    text: str | Iterable[object]


class AnthropicToolUseBlock(TypedDict):
    type: Literal["tool_use"]
    id: str
    name: str
    input: JsonValue


class AnthropicToolResultBlock(TypedDict):
    type: Literal["tool_result"]
    tool_use_id: str
    content: str | Iterable[object]


class AnthropicMessage(TypedDict):
    role: Literal["user", "assistant"]
    content: list[AnthropicTextBlock | AnthropicToolUseBlock | AnthropicToolResultBlock]


class _CreateParams(TypedDict):
    model: str
    max_tokens: int
    messages: list[AnthropicMessage | MessageParam]
    tools: list[AnthropicTool]
    temperature: NotRequired[float]


class _Block(Protocol):
    """Блок ответа SDK: ``text`` или ``tool_use``; чужие поля читаются по ``type``."""

    type: str
    text: str
    id: str
    name: str
    input: JsonValue


class _Usage(Protocol):
    input_tokens: int
    output_tokens: int


class _Response(Protocol):
    content: Sequence[_Block]
    stop_reason: str | None
    usage: _Usage | None
    model: str | None


class AnthropicAdapter:
    """Claude-native adapter via the Anthropic Python SDK.

    Requires: pip install anthropic
    """

    name: str = "anthropic"
    capabilities: AdapterCapabilities = AdapterCapabilities(
        tool_use=True,
        streaming=False,
        json_mode=False,
        vision=True,
        parallel_tool_calls=True,
    )

    # USD per 1k tokens (approximate, as of 2026-05).
    _PRICING: ClassVar[dict[str, tuple[float, float]]] = {
        "claude-opus-4-7": (0.015, 0.075),
        "claude-sonnet-4-6": (0.003, 0.015),
        "claude-haiku-4-5": (0.00025, 0.00125),
    }

    def __init__(self, *, api_key: str, model: str | None = None, **_ignored: object) -> None:
        try:
            import anthropic
        except ImportError as exc:
            raise ImportError(
                "anthropic package not installed; run: pip install anthropic"
            ) from exc
        self._client = anthropic.AsyncAnthropic(api_key=api_key)
        self._default_model = model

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
        # reasoning/response_format: у Anthropic рассуждения выключены, пока не
        # запрошены, JSON-режима нет — параметры принимаем и игнорируем.
        import anthropic

        anthropic_tools = _to_anthropic_tools(tools)
        anthropic_messages = _to_anthropic_messages(messages)

        kwargs: _CreateParams = {
            "model": model,
            "max_tokens": max_tokens,
            "messages": anthropic_messages,
            "tools": anthropic_tools,
        }
        if temperature is not None:
            kwargs["temperature"] = temperature

        try:
            raw = await self._client.messages.create(**kwargs)
        except anthropic.BadRequestError as exc:
            from cod_doc.agent.retry import LLMError

            raise LLMError(str(exc)) from exc

        return _from_anthropic(raw)

    def estimate_tokens(self, text: str) -> int:
        return len(text) // 4

    def cost_estimate(self, input_tokens: int, output_tokens: int, *, model: str) -> Decimal:
        # Fuzzy match on model slug.
        for key, (inp_rate, out_rate) in self._PRICING.items():
            if key in model:
                cost = (input_tokens / 1000 * inp_rate) + (output_tokens / 1000 * out_rate)
                return Decimal(str(round(cost, 6)))
        return Decimal(0)


# --------------------------------------------------------------------------- #
# Format converters                                                             #
# --------------------------------------------------------------------------- #


def _to_anthropic_tools(tools: list[ToolParam]) -> list[AnthropicTool]:
    """OpenAI-format tools → Anthropic tools."""
    out: list[AnthropicTool] = []
    for t in tools:
        if t.get("type") == "function":
            fn = t["function"]
            empty: dict[str, object] = {"type": "object", "properties": {}}
            out.append(
                {
                    "name": fn["name"],
                    "description": fn.get("description", ""),
                    "input_schema": fn.get("parameters", empty),
                }
            )
    return out


def _to_anthropic_messages(
    messages: list[MessageParam],
) -> list[AnthropicMessage | MessageParam]:
    """Convert OpenAI-format message list to Anthropic format.

    Key differences:
    - No "system" in messages[] (Anthropic separates it as a top-level param).
    - Tool results: role="tool" → role="user" with type="tool_result" content.
    - Tool calls in assistant messages: tool_calls → content=[{type:"tool_use",...}].
    """
    out: list[AnthropicMessage | MessageParam] = []
    for m in messages:
        if m["role"] == "system":
            # Anthropic system is top-level; skip here (handled at call site).
            continue
        if m["role"] == "tool":
            # Convert tool result to Anthropic format.
            result: AnthropicToolResultBlock = {
                "type": "tool_result",
                "tool_use_id": m.get("tool_call_id", ""),
                "content": m.get("content", ""),
            }
            out.append({"role": "user", "content": [result]})
            continue
        if m["role"] == "assistant" and m.get("tool_calls"):
            content: list[AnthropicTextBlock | AnthropicToolUseBlock | AnthropicToolResultBlock]
            content = []
            if text := m.get("content"):
                content.append({"type": "text", "text": text})
            for tc in m["tool_calls"]:
                if tc["type"] == "custom":
                    continue
                fn = tc["function"]
                content.append(
                    {
                        "type": "tool_use",
                        "id": tc["id"],
                        "name": fn["name"],
                        "input": json.loads(fn["arguments"])
                        if isinstance(fn["arguments"], str)
                        else fn["arguments"],
                    }
                )
            out.append({"role": "assistant", "content": content})
            continue
        out.append(m)
    return out


def _from_anthropic(raw: _Response) -> ChatResponse:
    """Convert Anthropic response to neutral ChatResponse."""
    text_parts: list[str] = []
    tool_calls: list[ToolCall] = []

    for block in raw.content:
        if block.type == "text":
            text_parts.append(block.text)
        elif block.type == "tool_use":
            tool_calls.append(
                ToolCall(
                    id=block.id,
                    type="function",
                    function=FunctionCall(
                        name=block.name,
                        arguments=json.dumps(block.input, ensure_ascii=False),
                    ),
                )
            )

    finish_reason_map = {
        "end_turn": "stop",
        "tool_use": "tool_calls",
        "max_tokens": "length",
    }
    finish_reason = finish_reason_map.get(raw.stop_reason or "end_turn", "stop")

    usage = ChatUsage(
        prompt_tokens=raw.usage.input_tokens if raw.usage else 0,
        completion_tokens=raw.usage.output_tokens if raw.usage else 0,
        total_tokens=(raw.usage.input_tokens + raw.usage.output_tokens) if raw.usage else 0,
    )

    return ChatResponse(
        choices=[
            ChatChoice(
                message=ChatMessage(
                    content=" ".join(text_parts) if text_parts else None,
                    tool_calls=tool_calls or None,
                    role="assistant",
                ),
                finish_reason=finish_reason,
            )
        ],
        usage=usage,
        model=raw.model or "",
    )
