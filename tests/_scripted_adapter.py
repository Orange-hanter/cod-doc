"""ScriptedAdapter — сценарный LLM-адаптер для тестов шлюза, хода, CLI и MCP (ASI-005).

В отличие от `MockAdapter` сценарий строгий: исчерпанный сценарий — ошибка теста,
а не ответ по умолчанию. Шаг — готовый `ChatResponse`, исключение (бросается) или
async-вызываемое (для задержек). Журнал `calls` хранит глубокие копии запросов.
"""

from __future__ import annotations

import copy
import inspect
import json
import uuid
from contextlib import contextmanager
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal

from cod_doc.agent.adapters import registry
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
from cod_doc.agent.retry import LLMError

if TYPE_CHECKING:
    import asyncio
    from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence

    Step = ChatResponse | BaseException | Callable[[], Awaitable[ChatResponse]]

_DEFAULT_USAGE = (100, 20)
_HTTP_BAD_REQUEST = 400


class ScriptedAdapter:
    """Отдаёт шаги сценария по одному на вызов `chat`."""

    def __init__(
        self,
        steps: Sequence[Step],
        *,
        name: str = "scripted",
        capabilities: AdapterCapabilities | None = None,
    ) -> None:
        self._steps: list[Step] = list(steps)
        self.name = name
        self.capabilities = capabilities or AdapterCapabilities(json_mode=True)
        self.calls: list[dict[str, Any]] = []

    @property
    def remaining(self) -> int:
        return len(self._steps)

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        *,
        model: str,
        max_tokens: int,
        temperature: float | None = None,
        reasoning: Reasoning | None = None,
        response_format: Literal["json"] | None = None,
    ) -> ChatResponse:
        self.calls.append(
            {
                "messages": copy.deepcopy(messages),
                "tools": copy.deepcopy(tools),
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "reasoning": reasoning,
                "response_format": response_format,
            }
        )
        if not self._steps:
            raise AssertionError("сценарий исчерпан")
        step = self._steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, ChatResponse):
            return step
        result = step()
        return await result if inspect.isawaitable(result) else result

    def estimate_tokens(self, text: str) -> int:
        return len(text) // 4

    def cost_estimate(self, input_tokens: int, output_tokens: int, *, model: str) -> Decimal:
        return Decimal(0)


# --------------------------------------------------------------------------- #
# Конструкторы шагов                                                            #
# --------------------------------------------------------------------------- #


def _response(message: ChatMessage, finish_reason: str, usage: tuple[int, int]) -> ChatResponse:
    prompt, completion = usage
    return ChatResponse(
        choices=[ChatChoice(message=message, finish_reason=finish_reason)],
        usage=ChatUsage(
            prompt_tokens=prompt, completion_tokens=completion, total_tokens=prompt + completion
        ),
    )


def text(content: str, *, usage: tuple[int, int] = _DEFAULT_USAGE) -> ChatResponse:
    return _response(ChatMessage(content=content, tool_calls=None), "stop", usage)


def cut(*, usage: tuple[int, int] = _DEFAULT_USAGE) -> ChatResponse:
    """Пустой ответ, оборванный по лимиту: reasoning-модель потратила бюджет на рассуждения."""
    return _response(ChatMessage(content="", tool_calls=None), "length", usage)


def _tc(name: str, arguments: Mapping[str, Any] | str, call_id: str | None = None) -> ToolCall:
    args = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
    return ToolCall(
        id=call_id or f"call_{uuid.uuid4().hex[:8]}",
        type="function",
        function=FunctionCall(name=name, arguments=args),
    )


def tool_call(
    name: str,
    arguments: Mapping[str, Any] | str,
    *,
    usage: tuple[int, int] = _DEFAULT_USAGE,
    call_id: str | None = None,
) -> ChatResponse:
    """`arguments` строкой — как есть (невалидный JSON для негативных кейсов)."""
    msg = ChatMessage(content=None, tool_calls=[_tc(name, arguments, call_id)])
    return _response(msg, "tool_calls", usage)


def tool_calls(
    *calls: tuple[str, Mapping[str, Any]], usage: tuple[int, int] = _DEFAULT_USAGE
) -> ChatResponse:
    msg = ChatMessage(content=None, tool_calls=[_tc(n, a) for n, a in calls])
    return _response(msg, "tool_calls", usage)


def json_action(
    action: Mapping[str, Any],
    *,
    wrap: Literal["prose", "fence"] | None = None,
    usage: tuple[int, int] = _DEFAULT_USAGE,
) -> ChatResponse:
    body = json.dumps(action, ensure_ascii=False)
    if wrap == "prose":
        body = f"Вот действие: {body} — готово."
    elif wrap == "fence":
        body = f"```json\n{body}\n```"
    return text(body, usage=usage)


def raise_reasoning_mandatory() -> BaseException:
    return LLMError(
        "Неверный запрос (400): Reasoning is mandatory for this model",
        retryable=False,
        status_code=_HTTP_BAD_REQUEST,
    )


def raise_status(status: int, message: str = "upstream") -> BaseException:
    """5xx и 429 повторяемы (как в `LLMError.from_openai`), остальные нет."""
    retryable = status >= 500 or status == 429
    return LLMError(f"HTTP {status}: {message}", retryable=retryable, status_code=status)


def hang(release: asyncio.Event, then: ChatResponse) -> Callable[[], Awaitable[ChatResponse]]:
    async def _step() -> ChatResponse:
        await release.wait()
        return then

    return _step


@contextmanager
def scripted_registered(
    adapter: ScriptedAdapter, name: str = "scripted"
) -> Iterator[ScriptedAdapter]:
    previous = registry._REGISTRY.get(name)
    registry.register_adapter(name, lambda _cfg: adapter)
    try:
        yield adapter
    finally:
        # Вернуть то, что было под этим именем до входа, а не удалять вслепую.
        if previous is None:
            registry._REGISTRY.pop(name, None)
        else:
            registry._REGISTRY[name] = previous
