"""ScriptedAdapter — сценарный LLM-адаптер для тестов шлюза, хода, CLI и MCP (ASI-005).

В отличие от `MockAdapter` сценарий строгий: исчерпанный сценарий — ошибка теста,
а не ответ по умолчанию. Шаг — готовый `ChatResponse`, исключение (бросается) или
async-вызываемое (для задержек). Журнал `calls` хранит глубокие копии запросов.

`from_config` — плагин `adapters.json` для стенда браузерных проверок (ASI-048):
сценарий читается из JSON-файла `COD_DOC_ASSIST_SCRIPT`.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
import uuid
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from cod_doc.agent.adapters import registry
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
from cod_doc.agent.retry import LLMError

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Mapping, Sequence

    from cod_doc.agent.adapters.base import MessageParam, ToolParam
    from cod_doc.config import Config

    Step = ChatResponse | BaseException | Callable[[], Awaitable[ChatResponse]]

_DEFAULT_USAGE = (100, 20)
_HTTP_BAD_REQUEST = 400
_HTTP_SERVER_ERROR = 500
#: Адаптер на версию файла сценария: сервер создаёт адаптер на каждый ход, а
#: сценарий из нескольких ходов (clarify → answer) должен продолжаться с места.
_FROM_FILE: dict[tuple[str, int], ScriptedAdapter] = {}


class ScriptedAdapter:
    """Отдаёт шаги сценария по одному на вызов `chat`."""

    def __init__(
        self,
        steps: Sequence[Step],
        *,
        name: str = "scripted",
        capabilities: AdapterCapabilities | None = None,
        loop: bool = False,
        chunk_chars: int = 5,
        delay_ms: int = 0,
    ) -> None:
        self._steps: list[Step] = list(steps)
        self._loop = loop  # отданный шаг уходит в конец очереди
        self.name = name
        self.capabilities = capabilities or AdapterCapabilities(json_mode=True)
        self.calls: list[dict[str, Any]] = []
        # stream_chat (ASI-081): размер фрагмента текста и аргументов, пауза между чанками
        self.chunk_chars = chunk_chars
        self.delay_ms = delay_ms

    @classmethod
    def from_config(cls, cfg: Config) -> ScriptedAdapter:
        """Сценарий из файла ``COD_DOC_ASSIST_SCRIPT``: ``{"loop": bool, "steps": [...]}``.

        Шаг — ``{"json": {...}}``, ``{"text": "..."}``, ``{"tool_call": {"name", "arguments"}}``
        или ``{"error": {"status": 500}}``; необязательны ``usage: {prompt, completion}`` и
        ``delay_ms``. Новая версия файла (``assist_stand.py scenario``) начинает сценарий заново.
        Верхние ``chunk_chars`` и ``delay_ms`` — нарезка и пауза между чанками ``stream_chat``.
        """
        raw = os.environ.get("COD_DOC_ASSIST_SCRIPT")
        if not raw:
            msg = "COD_DOC_ASSIST_SCRIPT не задан: нужен путь к JSON-сценарию ScriptedAdapter"
            raise RuntimeError(msg)
        path = Path(raw).resolve()
        key = (str(path), path.stat().st_mtime_ns)
        if key not in _FROM_FILE:
            data = json.loads(path.read_text(encoding="utf-8"))
            _FROM_FILE[key] = cls(
                [_file_step(entry) for entry in data["steps"]],
                loop=bool(data.get("loop")),
                capabilities=AdapterCapabilities(json_mode=True, streaming=True),
                chunk_chars=int(data.get("chunk_chars", 5)),
                delay_ms=int(data.get("delay_ms", 0)),
            )
        return _FROM_FILE[key]

    @property
    def remaining(self) -> int:
        return len(self._steps)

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
        stream: bool = False,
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
                "stream": stream,
            }
        )
        if not self._steps:
            raise AssertionError("сценарий исчерпан")
        step = self._steps.pop(0)
        if self._loop:
            self._steps.append(step)
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, ChatResponse):
            return step
        result = step()
        return await result if inspect.isawaitable(result) else result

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
        """Шаг сценария потоком: текст и аргументы по ``chunk_chars``, пауза ``delay_ms``.

        Первый чанк вызова несёт id и имя с пустыми аргументами, как у OpenAI; последний —
        ``finish_reason`` и ``usage``. Шаг-исключение бросается до первого чанка.
        """
        # Журнал — тот же, что у chat (с пометкой stream): ход виден в calls целиком.
        resp = await self.chat(
            messages, tools, model=model, max_tokens=max_tokens, temperature=temperature,
            reasoning=reasoning, stream=True,
        )  # fmt: skip
        choice = resp.choices[0]
        n = self.chunk_chars
        text = choice.message.content or ""
        chunks = [ChatChunk(content_delta=text[i : i + n]) for i in range(0, len(text), n)]
        for k, tc in enumerate(choice.message.tool_calls or ()):
            head = ToolCall(tc.id, "function", FunctionCall(tc.function.name, ""))
            chunks.append(ChatChunk(tool_call_delta=head, tool_call_index=k))
            args = tc.function.arguments
            chunks += [
                ChatChunk(
                    tool_call_delta=ToolCall("", "function", FunctionCall("", args[i : i + n])),
                    tool_call_index=k,
                )
                for i in range(0, len(args), n)
            ]
        chunks.append(ChatChunk(finish_reason=choice.finish_reason, usage=resp.usage))
        for i, chunk in enumerate(chunks):
            if i and self.delay_ms:
                await asyncio.sleep(self.delay_ms / 1000)
            yield chunk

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


def _file_step(entry: Mapping[str, Any]) -> Step:
    """Шаг сценария из записи JSON-файла (``ScriptedAdapter.from_config``)."""
    usage = entry.get("usage") or {}
    tokens = (
        int(usage.get("prompt", _DEFAULT_USAGE[0])),
        int(usage.get("completion", _DEFAULT_USAGE[1])),
    )
    out: ChatResponse | BaseException
    if "error" in entry:
        out = raise_status(int(entry["error"].get("status", _HTTP_SERVER_ERROR)))
    elif "tool_call" in entry:
        call = entry["tool_call"]
        out = tool_call(call["name"], call.get("arguments", {}), usage=tokens)
    elif "json" in entry:
        out = json_action(entry["json"], usage=tokens)
    elif "text" in entry:
        out = text(entry["text"], usage=tokens)
    else:
        raise ValueError(f"шаг сценария без ответа (json/text/tool_call/error): {entry}")
    delay_ms = entry.get("delay_ms")
    if not delay_ms:
        return out

    async def _delayed() -> ChatResponse:
        await asyncio.sleep(float(delay_ms) / 1000)
        if isinstance(out, BaseException):
            raise out
        return out

    return _delayed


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
