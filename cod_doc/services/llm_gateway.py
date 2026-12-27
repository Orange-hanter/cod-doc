"""llm_gateway — единая точка вызова LLM: маска, таймаут, фолбэк рассуждений, учёт (ASI-006).

Шлюз не открывает транзакций БД: расход пишет `GatewayContext.spend`, который строит
вызывающий (`llm_spend.recorder` для хода ассистента, замыкание над `record` внутри
открытой транзакции рутины). Остаток бюджета проверяет вызывающий. Повторы по статусам
(429/5xx) делает `with_retry` адаптера; шлюз добавляет только таймаут вызова с одним
повтором и фолбэк «Reasoning is mandatory» → `reasoning="minimal"`.

`openai` не импортируется на уровне модуля: `cod_doc.agent.retry` грузится лениво.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import inspect
import json as stdlib_json
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, TypedDict, cast

from cod_doc.services import llm_privacy
from cod_doc.services.llm_spend import Usage

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Coroutine, Sequence

    from cod_doc.agent.adapters.base import (
        ChatChunk,
        ChatMessage,
        ChatResponse,
        LLMAdapter,
        MessageParam,
        Reasoning,
        StreamingAdapter,
        ToolParam,
    )
    from cod_doc.config import Config
    from cod_doc.services.llm_privacy import PrivacyPolicy

_REASONING_MANDATORY_TEXT = "Reasoning is mandatory"
_HTTP_BAD_REQUEST = 400
_AUTH_STATUSES = frozenset({401, 403})
_BAD_REQUEST_STATUSES = frozenset({400, 404, 422})

# Кэш процесса: модели, которым нельзя выключить рассуждения.
_REASONING_MANDATORY: set[str] = set()
_MANDATORY_LOCK = threading.Lock()


class LLMGatewayError(RuntimeError):
    pass


class LLMUnavailableError(LLMGatewayError):
    """LLM не настроен на узле."""


class LLMCallError(LLMGatewayError):
    def __init__(
        self,
        message: str,
        *,
        code: Literal["timeout", "bad_request", "auth", "upstream", "empty", "unsupported"],
        retryable: bool,
        status_code: int | None = None,
        finish_reason: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.status_code = status_code
        self.finish_reason = finish_reason


@dataclass(frozen=True, slots=True)
class GatewayContext:
    policy: PrivacyPolicy
    spend: Callable[[Usage], None] | None = None
    timeout_s: float = 90.0
    retry_on_timeout: int = 1


@dataclass(frozen=True, slots=True)
class LLMReply:
    message: ChatMessage
    finish_reason: str
    model: str
    tokens_in: int
    tokens_out: int
    masked: int
    reasoning: Reasoning | None


class _StreamParams(TypedDict, total=False):
    """Параметры ``chat``/``stream_chat``, которые есть не у каждого адаптера."""

    reasoning: Reasoning


class _OptionalParams(_StreamParams, total=False):
    response_format: Literal["json"]


def is_available(cfg: Config) -> bool:
    """Тестовые/внешние адаптеры (mock, register_adapter) ключа не требуют."""
    return cfg.llm_adapter != "openai_compat" or cfg.is_configured


def adapter_from_config(cfg: Config) -> LLMAdapter:
    if not is_available(cfg):
        raise LLMUnavailableError("LLM не настроен: задайте API-ключ в /settings")
    from cod_doc.agent.adapters.registry import get_adapter_from_config

    return get_adapter_from_config(cfg)


def lite_model(cfg: Config) -> str:
    return cfg.lite_model.strip() or cfg.model


def _call_error(exc: Exception, status: int | None, retryable: bool) -> LLMCallError:
    if status in _AUTH_STATUSES:
        code: Literal["auth", "bad_request", "upstream"] = "auth"
    elif status in _BAD_REQUEST_STATUSES:
        code = "bad_request"
    else:
        code = "upstream"
    return LLMCallError(str(exc), code=code, retryable=retryable, status_code=status)


@functools.cache
def _chat_params(adapter_type: type, method: str = "chat") -> frozenset[str] | None:
    """Имена параметров метода класса адаптера; ``None`` — принимает ``**kwargs``."""
    try:
        params = inspect.signature(getattr(adapter_type, method)).parameters.values()
    except TypeError, ValueError:
        return None
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params):
        return None
    return frozenset(p.name for p in params)


def _accepts(adapter: LLMAdapter, name: str, method: str = "chat") -> bool:
    names = _chat_params(type(adapter), method)
    return names is None or name in names


class _AdapterTimeoutError(Exception):
    """TimeoutError, поднятый самим адаптером, а не дедлайном ``asyncio.wait_for``."""


async def _call_adapter(
    adapter: LLMAdapter,
    messages: list[MessageParam],
    tools: list[ToolParam],
    *,
    model: str,
    max_tokens: int,
    temperature: float | None,
    opt: _OptionalParams,
) -> ChatResponse:
    try:
        return await adapter.chat(
            messages, tools, model=model, max_tokens=max_tokens, temperature=temperature, **opt
        )
    except TimeoutError as exc:
        raise _AdapterTimeoutError from exc


async def chat(
    adapter: LLMAdapter,
    ctx: GatewayContext,
    messages: Sequence[MessageParam],
    *,
    model: str,
    max_tokens: int,
    tools: Sequence[ToolParam] | None = None,
    temperature: float | None = None,
    reasoning: Reasoning | None = "off",
    json: bool = False,
) -> LLMReply:
    from cod_doc.agent.retry import LLMError

    if json and not getattr(adapter.capabilities, "json_mode", False):
        # Адаптер без JSON-режима молча вернул бы свободный текст, и вызывающий упал бы
        # на разборе далеко отсюда; отказ здесь честнее (JSON-протокол — в промпте).
        raise LLMCallError(
            f"адаптер {adapter.name!r} не поддерживает JSON-режим ответа",
            code="unsupported",
            retryable=False,
        )
    guarded, masked = llm_privacy.guard_messages(ctx.policy, messages)
    with _MANDATORY_LOCK:
        effective = "minimal" if reasoning == "off" and model in _REASONING_MANDATORY else reasoning
    timeouts_left = ctx.retry_on_timeout
    while True:
        opt: _OptionalParams = {}
        # Внешний адаптер из adapters.json мог остаться со старой сигнатурой chat():
        # новые параметры передаются, только если он их принимает (иначе TypeError).
        if effective is not None and _accepts(adapter, "reasoning"):
            opt["reasoning"] = effective
        if json and _accepts(adapter, "response_format"):
            opt["response_format"] = "json"
        try:
            response: ChatResponse = await asyncio.wait_for(
                _call_adapter(
                    adapter,
                    guarded,
                    list(tools or ()),
                    model=model,
                    max_tokens=max_tokens,
                    temperature=temperature,
                    opt=opt,
                ),
                ctx.timeout_s,
            )
        except _AdapterTimeoutError as exc:
            # Таймаут внутри адаптера (сеть, клиент SDK), не наш дедлайн: другой текст,
            # чтобы диагностика не указывала на ctx.timeout_s.
            raise LLMCallError(
                f"адаптер {adapter.name!r}: таймаут соединения с LLM ({exc.__cause__})",
                code="timeout",
                retryable=True,
            ) from exc
        except TimeoutError as exc:
            if timeouts_left <= 0:
                raise LLMCallError(
                    f"LLM не ответила за {ctx.timeout_s:g} с", code="timeout", retryable=True
                ) from exc
            timeouts_left -= 1
        except LLMError as exc:
            if (
                exc.status_code == _HTTP_BAD_REQUEST
                and _REASONING_MANDATORY_TEXT in str(exc)
                and effective == "off"
            ):
                with _MANDATORY_LOCK:
                    _REASONING_MANDATORY.add(model)
                effective = "minimal"
                continue
            raise _call_error(exc, exc.status_code, exc.retryable) from exc
        else:
            return _reply(ctx, response, model, masked, effective)


def _reply(
    ctx: GatewayContext,
    response: ChatResponse,
    model: str,
    masked: int,
    effective: Reasoning | None,
) -> LLMReply:
    """Учесть расход вызова (и пустого ответа: он оплачен) и вернуть первый вариант."""
    usage = response.usage
    if ctx.spend is not None:
        ctx.spend(Usage(1, usage.prompt_tokens, usage.completion_tokens))
    if not response.choices:
        raise LLMCallError("LLM вернула ответ без choices", code="empty", retryable=False)
    choice = response.choices[0]
    msg = choice.message
    if not (msg.content or "").strip() and not msg.tool_calls:
        hint = (
            " Ответ оборван по лимиту токенов: у reasoning-модели рассуждения съели бюджет,"
            " увеличьте max_tokens или выключите рассуждения."
            if choice.finish_reason == "length"
            else ""
        )
        raise LLMCallError(
            f"LLM вернула пустой ответ (finish_reason={choice.finish_reason}).{hint}",
            code="empty",
            retryable=False,
            finish_reason=choice.finish_reason,
        )
    return LLMReply(
        message=msg,
        finish_reason=choice.finish_reason,
        model=response.model or model,
        tokens_in=usage.prompt_tokens,
        tokens_out=usage.completion_tokens,
        masked=masked,
        reasoning=effective,
    )


def _estimate(adapter: LLMAdapter, messages: list[MessageParam], got: list[ChatChunk]) -> Usage:
    """Расход потока без usage провайдера: оценка по промпту и полученному."""
    out = "".join(
        (c.content_delta or "")
        + (c.tool_call_delta.function.arguments if c.tool_call_delta else "")
        for c in got
    )
    prompt = adapter.estimate_tokens(stdlib_json.dumps(messages, ensure_ascii=False))
    return Usage(1, prompt, adapter.estimate_tokens(out))


async def stream(
    adapter: LLMAdapter,
    ctx: GatewayContext,
    messages: Sequence[MessageParam],
    *,
    model: str,
    max_tokens: int,
    on_chunk: Callable[[ChatChunk], Awaitable[None]],
    tools: Sequence[ToolParam] | None = None,
    temperature: float | None = None,
    reasoning: Reasoning | None = "off",
) -> LLMReply:
    """Потоковый вызов (ASI-082): итог — как у ``chat``, каждый чанк — в ``on_chunk``.

    Маска та же. ``ctx.timeout_s`` — предел тишины между чанками; повтор (таймаут, фолбэк
    рассуждений) — только пока не пришло ни одного чанка. Расход пишется один раз: по
    ``usage`` финального чанка, а при обрыве (ошибка, таймаут, исключение ``on_chunk``,
    отмена) — оценкой по полученному, чтобы оборванный поток не был бесплатным.
    """
    from cod_doc.agent.adapters.base import ChatUsage, accumulate_chunks
    from cod_doc.agent.retry import LLMError

    guarded, masked = llm_privacy.guard_messages(ctx.policy, messages)
    with _MANDATORY_LOCK:
        effective = "minimal" if reasoning == "off" and model in _REASONING_MANDATORY else reasoning
    timeouts_left = ctx.retry_on_timeout
    while True:
        opt: _StreamParams = {}
        if effective is not None and _accepts(adapter, "reasoning", "stream_chat"):
            opt["reasoning"] = effective
        got: list[ChatChunk] = []
        done = False
        try:
            # Без stream_chat — AttributeError: вызывающий проверяет supports_streaming.
            chunks = cast("StreamingAdapter", adapter).stream_chat(
                guarded, list(tools or ()), model=model, max_tokens=max_tokens,
                temperature=temperature, **opt,
            )  # fmt: skip
            async with contextlib.aclosing(chunks):
                while True:
                    try:
                        chunk = await asyncio.wait_for(anext(chunks), ctx.timeout_s)
                    except StopAsyncIteration:
                        break
                    got.append(chunk)
                    await on_chunk(chunk)
            done = True
            break
        except TimeoutError as exc:
            if got or timeouts_left <= 0:
                raise LLMCallError(
                    f"LLM молчит дольше {ctx.timeout_s:g} с", code="timeout", retryable=True
                ) from exc
            timeouts_left -= 1
        except LLMError as exc:
            if (
                not got
                and exc.status_code == _HTTP_BAD_REQUEST
                and _REASONING_MANDATORY_TEXT in str(exc)
                and effective == "off"
            ):
                with _MANDATORY_LOCK:
                    _REASONING_MANDATORY.add(model)
                effective = "minimal"
                continue
            raise _call_error(exc, exc.status_code, exc.retryable) from exc
        finally:
            if got and not done and ctx.spend is not None:
                ctx.spend(_estimate(adapter, guarded, got))
    response = accumulate_chunks(got)
    if not any(c.usage for c in got):
        used = _estimate(adapter, guarded, got)
        response.usage = ChatUsage(
            used.tokens_in, used.tokens_out, used.tokens_in + used.tokens_out
        )
    return _reply(ctx, response, model, masked, effective)


def chat_sync(
    adapter: LLMAdapter,
    ctx: GatewayContext,
    messages: Sequence[MessageParam],
    *,
    model: str,
    max_tokens: int,
    tools: Sequence[ToolParam] | None = None,
    temperature: float | None = None,
    reasoning: Reasoning | None = "off",
    json: bool = False,
) -> LLMReply:
    """Синхронная обёртка над `chat`.

    Адаптер должен быть свежим на вызов (`adapter_from_config(cfg)`): `AsyncOpenAI`
    привязан к циклу первого вызова, а здесь каждый вызов идёт в новом цикле.
    Внутри работающего цикла корутина исполняется в рабочем потоке с копией contextvars.
    """

    def coro() -> Coroutine[object, None, LLMReply]:
        return chat(
            adapter,
            ctx,
            messages,
            model=model,
            max_tokens=max_tokens,
            tools=tools,
            temperature=temperature,
            reasoning=reasoning,
            json=json,
        )

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro())
    ctx_vars = contextvars.copy_context()
    with ThreadPoolExecutor(max_workers=1) as pool:
        # корутину создаёт рабочий поток, иначе она привяжется к чужому циклу
        return pool.submit(lambda: ctx_vars.run(lambda: asyncio.run(coro()))).result()
