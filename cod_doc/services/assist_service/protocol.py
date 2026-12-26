"""Протокол действий ассистента (RFC 37 §13.4, ASI-020).

Каждый ответ модели — одно действие одной схемы: read, ready, ask, propose, answer.
Модели pydantic служат и валидатором, и источником JSON-схемы. Проверка цитат здесь
не делается: это ``citations.validate_blocks`` (здесь форма и права, там evidence).

    python -m cod_doc.services.assist_service.protocol --check|--write
сверяет и переписывает блок схемы в skills/assist/SKILL.md.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    WithJsonSchema,
)

from cod_doc.domain.entities import AssistMode
from cod_doc.domain.json_types import JsonObject, JsonValue
from cod_doc.services import curator_ops, model_catalog
from cod_doc.services.assist_service import read_tools
from cod_doc.services.assist_service.citations import STRICT_CITE_OPS, extract_cites
from cod_doc.services.assist_service.prompts import SCHEMA_END as _END
from cod_doc.services.assist_service.prompts import SCHEMA_START as _START

if TYPE_CHECKING:
    from collections.abc import Sequence

    from openai.types.chat import ChatCompletionUserMessageParam
    from pydantic_core import ErrorDetails

    from cod_doc.agent.adapters.base import (
        ChatChunk,
        ChatMessage,
        LLMAdapter,
        MessageParam,
        ToolCall,
        ToolParam,
    )

MAX_READ_CALLS: Final = 4
MIN_OPTIONS: Final = 2
MAX_OPTIONS: Final = 4
MAX_PROPOSALS: Final = 5
MAX_ASK_CHARS: Final = 300
MAX_OPTION_CHARS: Final = 120
MAX_RATIONALE_CHARS: Final = 600
MAX_REPAIR_CHARS: Final = 600
MAX_REPAIR_ERRORS: Final = 3
TOOLS_FAILURES_TO_JSON: Final = 2
_EXIT_DRIFT: Final = 1

SKILL_PATH: Final = Path(__file__).resolve().parents[2] / "skills" / "assist" / "SKILL.md"

_CiteId = Annotated[str, Field(pattern=r"^E[0-9]+$")]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# Схема для модели — «любой объект»: рекурсивные ``$defs`` JsonObject ей не нужны.
_Args = Annotated[
    JsonObject,
    WithJsonSchema({"additionalProperties": True, "title": "Args", "type": "object"}),
]


class ReadCall(_Strict):
    tool: str
    args: _Args


class BlockIn(_Strict):
    text: str = Field(min_length=1)
    cites: list[_CiteId] = []


class Read(_Strict):
    action: Literal["read"]
    calls: list[ReadCall] = Field(min_length=1, max_length=MAX_READ_CALLS)


class Ready(_Strict):
    action: Literal["ready"]


class Ask(_Strict):
    action: Literal["ask"]
    ask: str = Field(max_length=MAX_ASK_CHARS)
    why: str = Field(max_length=MAX_ASK_CHARS)
    options: list[Annotated[str, Field(max_length=MAX_OPTION_CHARS)]] = Field(
        min_length=MIN_OPTIONS, max_length=MAX_OPTIONS
    )


class ProposalIn(_Strict):
    op: str
    args: _Args
    rationale: str = Field(max_length=MAX_RATIONALE_CHARS)
    basis: list[_CiteId] = Field(min_length=1)
    # поле тела операции -> блоки; в ADR четыре текстовых поля
    body_blocks: dict[str, list[BlockIn]] | None = None


class Propose(_Strict):
    action: Literal["propose"]
    proposals: list[ProposalIn] = Field(min_length=1, max_length=MAX_PROPOSALS)
    answer: list[BlockIn] = Field(min_length=1)


class RemarkIn(_Strict):
    severity: Literal["info", "warn", "error"]
    text: str
    ref: str | None = None
    cites: list[_CiteId]


class Answer(_Strict):
    action: Literal["answer"]
    blocks: list[BlockIn] = Field(min_length=1)
    assumptions: list[str] = []
    remarks: list[RemarkIn] = []


Action = Annotated[Read | Ready | Ask | Propose | Answer, Field(discriminator="action")]
AnyAction = Read | Ready | Ask | Propose | Answer
ACTION_NAMES: Final = ("read", "ready", "ask", "propose", "answer")
_MODELS: Final[dict[str, type[_Strict]]] = {
    "read": Read,
    "ready": Ready,
    "ask": Ask,
    "propose": Propose,
    "answer": Answer,
}
_ADAPTER: Final[TypeAdapter[AnyAction]] = TypeAdapter(Action)

ErrorCode = Literal[
    "no_json", "ambiguous", "schema", "not_allowed", "unknown_tool", "op_not_allowed", "proposal"
]


class ActionParseError(Exception):
    def __init__(self, code: ErrorCode, repair_text: str, *, transport_failure: bool = False):
        super().__init__(f"{code}: {repair_text}")
        self.code = code
        self.repair_text = repair_text[:MAX_REPAIR_CHARS]
        self.transport_failure = transport_failure


@dataclass(frozen=True, slots=True)
class ParseOutcome:
    action: AnyAction
    fallback_text: bool = False  # ответ был текстом без действия
    dropped: tuple[str, ...] = ()  # что отброшено без ошибки


@dataclass(frozen=True, slots=True)
class Allowed:
    actions: frozenset[str]
    tools: frozenset[str]  # Lens.read_tools
    ops: frozenset[str]  # policy.Allowed.ops; пусто в discuss/check
    mode: AssistMode


# --- разбор ------------------------------------------------------------------


def _scan_objects(text: str) -> list[JsonObject]:
    """JSON-объекты верхнего уровня из текста: сбалансированные скобки с учётом строк."""
    found: list[JsonObject] = []
    i = 0
    while (i := text.find("{", i)) != -1:
        depth, j, in_str, esc = 0, i, False, False
        end = -1
        for j in range(i, len(text)):
            ch = text[j]
            if in_str:
                in_str, esc = (ch != '"' or esc), (ch == "\\" and not esc)
            elif ch == '"':
                in_str = True
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    end = j
                    break
        if end == -1:
            break
        try:
            obj = json.loads(text[i : end + 1])
        except ValueError:
            i += 1
            continue
        if isinstance(obj, dict):
            found.append(obj)
        i = end + 1
    return found


def _ru_error(err: ErrorDetails) -> str:
    kind = err["type"]
    ctx = err.get("ctx") or {}
    path = ".".join(str(x) for x in err["loc"]) or "ответ"
    if kind == "too_short":
        what = f"слишком мало элементов или символов (минимум {ctx.get('min_length')})"
    elif kind == "too_long":
        what = f"слишком много элементов или символов (максимум {ctx.get('max_length')})"
    elif kind == "string_pattern_mismatch":
        what = "идентификатор должен иметь вид E<число>"
    elif kind in ("literal_error", "union_tag_invalid"):
        path = path if kind == "literal_error" else "action"
        what = f"недопустимое значение; допустимо: {', '.join(ACTION_NAMES)}"
    elif kind == "union_tag_not_found":
        path, what = "action", "нет обязательного поля"
    else:
        what = {
            "missing": "нет обязательного поля",
            "extra_forbidden": "лишнее поле",
        }.get(kind, f"неверное значение ({err['msg']})")
    return f"{path}: {what}"


def _schema_error(exc: ValidationError) -> ActionParseError:
    lines = [_ru_error(e) for e in exc.errors()[:MAX_REPAIR_ERRORS]]
    text = "Действие не принято по схеме. " + "; ".join(lines) + ". Верни одно действие по схеме."
    return ActionParseError("schema", text)


def validate_action(data: object) -> AnyAction:
    try:
        return _ADAPTER.validate_python(data)
    except ValidationError as exc:
        raise _schema_error(exc) from None


_FINAL_ACTIONS: Final = frozenset({"answer", "propose"})
_FINAL_FIELDS: Final = frozenset({"answer", "blocks", "proposals", "remarks", "assumptions"})
_DRAFT_READY: Final = ParseOutcome(
    Ready(action="ready"), dropped=("итог яруса чтения отброшен: ответ пишет основной ярус",)
)


def _is_draft(cands: Sequence[JsonObject], content: str, allowed: Allowed) -> bool:
    """Ответ шага чтения — итог: answer/propose (любой формы), ready с ответом или проза.

    Шаг чтения — ready разрешён, итоговые действия нет: так только у отдельного lite-яруса.
    """
    if "ready" not in allowed.actions or not allowed.actions.isdisjoint(_FINAL_ACTIONS):
        return False
    if not cands:  # обрезанная разметка вызова — не итог
        return bool(content.strip()) and _DSML not in content
    if len(cands) > 1:
        return False
    action = cands[0].get("action")
    return action in _FINAL_ACTIONS or (
        action == "ready" and not _FINAL_FIELDS.isdisjoint(cands[0])
    )


# Родная разметка вызова DeepSeek вместо JSON (замер node-diag, 2026-12-03).
MAX_DSML_CHARS: Final = 16_000
_DSML: Final = "｜DSML｜"
_DSML_INVOKE: Final = f'<{_DSML} invoke name="'
_DSML_INVOKE_END: Final = f"</{_DSML} invoke>"
_DSML_PARAM: Final = f'<{_DSML} parameter name="'
_DSML_PARAM_END: Final = f"</{_DSML} parameter>"
_ZERO_WIDTH: Final = dict.fromkeys(map(ord, "​‌‍⁠﻿"))


def _dsml_params(body: str) -> JsonObject | None:
    """``parameter``-теги тела invoke: ``string="true"`` — строка как есть, иначе JSON."""
    params: JsonObject = {}
    pos = 0
    while (start := body.find(_DSML_PARAM, pos)) != -1:
        head_end = body.find(">", start)
        end = body.find(_DSML_PARAM_END, head_end) if head_end != -1 else -1
        if end == -1:
            return None
        name, _, attrs = body[start + len(_DSML_PARAM) : head_end].partition('"')
        raw = body[head_end + 1 : end]
        if 'string="true"' in attrs:
            params[name] = raw
        else:
            try:
                params[name] = json.loads(raw)
            except ValueError:
                return None
        pos = end + len(_DSML_PARAM_END)
    return params


def _dsml_read(content: str) -> JsonObject | None:
    """Разметка DSML -> действие read; ``None`` — не DSML или не ложится на read чисто.

    ``invoke name="read"`` с единственным параметром ``calls`` — список вызовов;
    ``invoke name=<тул>`` — один вызов, параметры — его args. Разбор линейный (``find``).
    """
    if _DSML not in content or len(content) > MAX_DSML_CHARS:
        return None
    text = content.translate(_ZERO_WIDTH)
    calls: list[JsonValue] = []
    pos = 0
    while (start := text.find(_DSML_INVOKE, pos)) != -1:
        name_end = text.find('">', start)
        end = text.find(_DSML_INVOKE_END, name_end) if name_end != -1 else -1
        if end == -1:
            return None
        name = text[start + len(_DSML_INVOKE) : name_end]
        params = _dsml_params(text[name_end + 2 : end])
        if params is None:
            return None
        if name != "read":
            calls.append({"tool": name, "args": params})
        elif params.keys() == {"calls"} and isinstance(params["calls"], list):
            calls += params["calls"]
        else:
            return None
        pos = end + len(_DSML_INVOKE_END)
    return {"action": "read", "calls": calls} if calls else None


def parse_json_reply(content: str, allowed: Allowed) -> ParseOutcome:
    if (dsml := _dsml_read(content)) is not None:
        return check(validate_action(dsml), allowed)
    objs = _scan_objects(content)
    with_action = [o for o in objs if "action" in o]
    cands = with_action or objs
    if _is_draft(cands, content, allowed):  # итог пишет основной ярус
        return _DRAFT_READY
    if len(cands) > 1:
        raise ActionParseError(
            "ambiguous", "В ответе несколько JSON-объектов. Верни ровно одно действие."
        )
    if not cands:
        if content.strip() and "answer" in allowed.actions:
            block = BlockIn(text=content, cites=list(extract_cites(content)))
            return ParseOutcome(Answer(action="answer", blocks=[block]), fallback_text=True)
        raise ActionParseError("no_json", "В ответе нет JSON-объекта действия. Верни его по схеме.")
    return check(validate_action(cands[0]), allowed)


def check(action: AnyAction, allowed: Allowed) -> ParseOutcome:
    """Права: действие, тулы чтения, операции; remarks только в check."""
    if action.action not in allowed.actions:
        raise ActionParseError(
            "not_allowed",
            f"Действие {action.action!r} сейчас недоступно; разрешены: "
            f"{', '.join(sorted(allowed.actions))}.",
        )
    if isinstance(action, Read):
        for c in action.calls:
            if c.tool not in allowed.tools:
                raise ActionParseError(
                    "unknown_tool",
                    f"Тул {c.tool!r} недоступен; доступны: {', '.join(sorted(allowed.tools))}.",
                )
    if isinstance(action, Propose):
        for pr in action.proposals:
            if pr.op not in allowed.ops:
                raise ActionParseError(
                    "op_not_allowed",
                    f"Операция {pr.op!r} недоступна; допустимы: "
                    f"{', '.join(sorted(allowed.ops)) or 'нет'}.",
                )
    if isinstance(action, Answer) and action.remarks and allowed.mode != AssistMode.CHECK:
        n = len(action.remarks)
        dropped = (f"remarks: {n} отброшено вне режима check",)
        return ParseOutcome(action.model_copy(update={"remarks": []}), dropped=dropped)
    return ParseOutcome(action)


def repair_message(error: ActionParseError) -> ChatCompletionUserMessageParam:
    return {"role": "user", "content": error.repair_text}


# --- схема -------------------------------------------------------------------

_HINTS: Final = {
    "read": f"read — 1–{MAX_READ_CALLS} вызовов тулов чтения",
    "ready": "ready — прочитанного хватает; ответ напишет следующий шаг",
    "ask": (
        f"ask — уточнение: ask и why до {MAX_ASK_CHARS} символов, "
        f"{MIN_OPTIONS}–{MAX_OPTIONS} вариантов до {MAX_OPTION_CHARS} символов"
    ),
    "propose": (
        f"propose — 1–{MAX_PROPOSALS} предложений: op и его args, rationale до "
        f"{MAX_RATIONALE_CHARS} символов, basis — цитаты; answer — блоки для человека"
    ),
    "answer": "answer — блоки {text, cites}; необязательно assumptions — догадки",
}
_ANY: Final = "…"
_CITED: Final = BlockIn(text=f"{_ANY} [E1]", cites=["E1"])


def _read_example(allowed: Allowed) -> Read:
    defs = read_tools.function_defs(allowed.tools)
    if not defs:  # блок SKILL.md: перечня тулов нет
        return Read(action="read", calls=[ReadCall(tool="doc_get", args={"doc_key": _ANY})])
    fn = defs[0]["function"]
    required = fn["parameters"].get("required")
    args: JsonObject = dict.fromkeys(required if isinstance(required, list) else (), _ANY)
    return Read(action="read", calls=[ReadCall(tool=fn["name"], args=args)])


def _propose_example(allowed: Allowed) -> Propose:
    op = min(allowed.ops, default=None)
    spec = STRICT_CITE_OPS.get(op or "")
    params = curator_ops.CURATOR_OPS[op].params if op else None
    proposal = ProposalIn(
        op=op or _ANY,
        args=dict[str, JsonValue].fromkeys(params.required, _ANY) if params else {},
        rationale=_ANY,
        basis=["E1"],
        body_blocks={(spec.required or spec.fields)[0]: [_CITED]} if spec else None,
    )
    return Propose(action="propose", proposals=[proposal], answer=[_CITED])


def _example(name: str, allowed: Allowed) -> _Strict:
    """Минимальный пример действия — экземпляр модели: невалидный пример не соберётся."""
    if name == "read":
        return _read_example(allowed)
    if name == "propose":
        return _propose_example(allowed)
    if name == "ask":
        return Ask(action="ask", ask=_ANY, why=_ANY, options=[_ANY] * MIN_OPTIONS)
    if name == "answer":
        remarks = [RemarkIn(severity="warn", text=_ANY, cites=["E1"])]
        return Answer(
            action="answer",
            blocks=[_CITED],
            remarks=remarks if allowed.mode is AssistMode.CHECK else [],
        )
    return Ready(action="ready")


def prompt_schema(allowed: Allowed) -> str:
    """Форма только разрешённых на шаге действий — в системный промпт транспорта json."""
    lines = [
        f"{_HINTS[n]}:\n  {_example(n, allowed).model_dump_json(exclude_defaults=True)}"
        for n in ACTION_NAMES
        if n in allowed.actions
    ]
    return "Ответ — один JSON-объект, одно действие:\n" + "\n".join(lines)


def schema_text() -> str:
    """Текст блока в SKILL.md: все пять действий."""
    every = Allowed(frozenset(ACTION_NAMES), frozenset(), frozenset(), AssistMode.GENERATE)
    return prompt_schema(every)


def action_json_schema(allowed: Allowed | None = None) -> JsonObject:
    schema: JsonObject = _ADAPTER.json_schema()
    if allowed is not None:
        keep = {f"#/$defs/{_MODELS[n].__name__}" for n in allowed.actions}
        variants = schema["oneOf"]
        assert isinstance(variants, list)
        schema["oneOf"] = [v for v in variants if isinstance(v, dict) and v["$ref"] in keep]
        schema.pop("discriminator", None)
    return schema


# --- транспорт tools (ASI-021) -----------------------------------------------

Transport = Literal["tools", "json"]
# служебные функции: имя функции -> действие (имя функции заменяет поле action)
_SERVICE_FN: Final = {"ask_user": "ask", "propose": "propose", "answer": "answer", "ready": "ready"}
_TRANSPORT_CODES: Final = frozenset({"schema", "unknown_tool", "ambiguous"})
_SERVICE_DESC: Final = {
    "ask_user": "Уточнение пользователю: один вопрос и 2–4 варианта ответа.",
    "propose": "Предложения изменений с обоснованием и ответ человеку.",
    "answer": "Ответ блоками {text, cites}.",
    "ready": "Читать больше не нужно.",
}


def select_transport(
    model: str, adapter: LLMAdapter, *, forced: Transport | None = None
) -> Transport:
    if forced is not None:
        return forced
    if not adapter.capabilities.tool_use:
        return "json"
    return "tools" if model_catalog.supports_tool_calls(model) else "json"


@dataclass(slots=True)
class TransportState:
    """Две неудачи tools за сессию — json до конца сессии; успех счётчик не сбрасывает."""

    protocol: Transport
    failures: int = 0

    def record_failure(self) -> None:
        self.failures += 1
        if self.failures >= TOOLS_FAILURES_TO_JSON:
            self.protocol = "json"


def function_defs(allowed: Allowed) -> list[ToolParam]:
    defs = read_tools.function_defs(allowed.tools) if "read" in allowed.actions else []
    for fn, action in _SERVICE_FN.items():
        if action not in allowed.actions:
            continue
        params = _MODELS[action].model_json_schema()
        params["properties"].pop("action", None)
        params["required"] = [r for r in params.get("required", []) if r != "action"]
        params.pop("title", None)
        defs.append(
            {
                "type": "function",
                "function": {
                    "name": fn,
                    "description": _SERVICE_DESC[fn],
                    "parameters": params,
                },
            }
        )
    return defs


def _load_args(call: ToolCall) -> JsonObject:
    name = call.function.name
    try:
        args = json.loads(call.function.arguments.strip() or "{}")
    except ValueError:
        args = None
    if not isinstance(args, dict):
        raise ActionParseError("schema", f"Аргументы функции {name} должны быть JSON-объектом.")
    return args


def _parse_calls(calls: Sequence[ToolCall], allowed: Allowed) -> ParseOutcome:
    service = [c for c in calls if c.function.name in _SERVICE_FN]
    if service:
        if len(calls) > 1:
            raise ActionParseError(
                "ambiguous", "В ответе несколько вызовов. Вызови ровно одну функцию-действие."
            )
        c = service[0]
        data = {**_load_args(c), "action": _SERVICE_FN[c.function.name]}
        if _is_draft([data], "", allowed):
            return _DRAFT_READY
        return check(validate_action(data), allowed)
    read = [ReadCall(tool=c.function.name, args=_load_args(c)) for c in calls]
    dropped: tuple[str, ...] = ()
    if len(read) > MAX_READ_CALLS:
        dropped = (f"read: {len(read) - MAX_READ_CALLS} вызовов сверх {MAX_READ_CALLS}",)
    out = check(Read(action="read", calls=read[:MAX_READ_CALLS]), allowed)
    return ParseOutcome(out.action, out.fallback_text, dropped + out.dropped)


def parse_tool_reply(message: ChatMessage, allowed: Allowed) -> ParseOutcome:
    try:
        if message.tool_calls:
            return _parse_calls(message.tool_calls, allowed)
        return parse_json_reply(message.content or "", allowed)
    except ActionParseError as e:
        e.transport_failure = e.code in _TRANSPORT_CODES
        raise


def tool_result_messages(
    message: ChatMessage, results: Sequence[tuple[str, str]]
) -> list[MessageParam]:
    """Сообщение ассистента с tool_calls и по одному role=tool на вызов."""
    out: list[MessageParam] = [message.model_dump()]
    out += [{"role": "tool", "tool_call_id": cid, "content": text} for cid, text in results]
    return out


# --- поток ответа (ASI-082) --------------------------------------------------


@dataclass(frozen=True, slots=True)
class StreamEvent:
    """Событие потока хода: ``block`` — блок ответа, ``reset`` — показанное отменяется."""

    kind: Literal["block", "reset"]
    index: int = 0
    text: str = ""
    cites: tuple[str, ...] = ()
    #: Цитата проверена реестром evidence (``citations.validate_blocks``); ставит цикл хода.
    confirmed: bool = False


RESET: Final = StreamEvent("reset")


class BlockStreamParser:
    """Инкрементальный разбор действия answer: блоки — по мере закрытия объектов ``blocks``.

    Вход — JSON по частям: ``content`` на транспорте json, аргументы функции на tools.
    Автомат по глубине скобок и состоянию строки; закрытый объект массива ``blocks``
    проходит ту же схему ``BlockIn``, что итоговое действие. Действие не ``answer`` или блок
    не по схеме — одно ``reset`` и тишина. Текст без JSON (фолбэк §18) потоком не идёт:
    что он станет ответом, а не прозой перед JSON, видно только в конце.
    """

    def __init__(self, transport: Transport) -> None:
        self._tools = transport == "tools"
        self._buf = ""
        self._pos = 0
        self._stack: list[str] = []
        self._in_str = self._esc = self._colon = self._in_blocks = False
        self._str_at = self._elem_at = 0
        self._key: str | None = None
        self._action: str | None = None
        self._pending: list[BlockIn] = []  # блоки, пришедшие раньше поля action
        self._sent = 0
        self._muted = self._done = False
        self._out: list[StreamEvent] = []

    @property
    def action(self) -> str | None:
        return self._action

    def feed_chunk(self, chunk: ChatChunk) -> list[StreamEvent]:
        if not self._tools:
            return self.feed(chunk.content_delta or "")
        d = chunk.tool_call_delta
        if d is None:  # текст на tools станет ответом, только если вызова не будет
            return []
        if chunk.tool_call_index:  # второй вызов: итог — ambiguous и починка
            return self.reset()
        if d.function.name:
            self._set_action(_SERVICE_FN.get(d.function.name, "read"))
        return self.feed(d.function.arguments)

    def feed(self, fragment: str) -> list[StreamEvent]:
        if not self._muted:
            self._buf += fragment
            while self._pos < len(self._buf) and not (self._muted or self._done):
                ch = self._buf[self._pos]
                if self._in_str:
                    self._string(ch)
                else:
                    self._structure(ch)
                self._pos += 1
        out, self._out = self._out, []
        return out

    def reset(self) -> list[StreamEvent]:
        self._mute()
        return self.feed("")

    def _mute(self) -> None:
        if not self._muted:
            self._muted = True
            self._out.append(RESET)

    def _string(self, ch: str) -> None:
        if self._esc:
            self._esc = False
        elif ch == "\\":
            self._esc = True
        elif ch == '"':
            self._in_str = False
            if len(self._stack) == 1:  # ключ или строковое значение верхнего объекта
                value = json.loads(self._buf[self._str_at : self._pos + 1])
                if not self._colon:
                    self._key = value
                elif self._key == "action" and not self._tools:
                    self._set_action(value)

    def _structure(self, ch: str) -> None:
        if not self._stack:
            if ch == "{":  # текст до первого объекта пропускается
                self._stack.append(ch)
        elif ch == '"':
            self._in_str, self._str_at = True, self._pos
        elif ch in ":," and len(self._stack) == 1:
            self._colon = ch == ":"
        elif ch in "{[":
            if ch == "[" and len(self._stack) == 1 and self._colon and self._key == "blocks":
                self._in_blocks = True
            self._stack.append(ch)
            if ch == "{" and self._in_blocks and len(self._stack) == 3:  # noqa: PLR2004
                self._elem_at = self._pos
        elif ch in "}]":
            self._close(ch)

    def _close(self, ch: str) -> None:
        self._stack.pop()
        depth = len(self._stack)
        if self._in_blocks and ch == "}" and depth == 2:  # noqa: PLR2004 — объект в blocks
            self._block(self._buf[self._elem_at : self._pos + 1])
        elif self._in_blocks and depth == 1:
            self._in_blocks = False
        elif depth == 0:
            self._done = True
            if self._action is None:  # объект без action: итог его не примет
                self._mute()

    def _block(self, raw: str) -> None:
        try:
            block = BlockIn.model_validate_json(raw)
        except ValidationError:
            self._mute()
            return
        if self._action is None:
            self._pending.append(block)
        else:
            self._emit(block)

    def _emit(self, block: BlockIn) -> None:
        self._out.append(StreamEvent("block", self._sent, block.text, tuple(block.cites)))
        self._sent += 1

    def _set_action(self, name: str) -> None:
        self._action = name
        if name != "answer":
            self._mute()
            return
        for block in self._pending:
            self._emit(block)
        self._pending.clear()


# --- CLI ---------------------------------------------------------------------


def _rewrite(text: str) -> str:
    head, rest = text.split(_START, 1)
    tail = rest.split(_END, 1)[1]
    return f"{head}{_START}\n{schema_text()}\n{_END}{tail}"


def run(argv: list[str] | None = None, path: Path = SKILL_PATH) -> int:
    parser = argparse.ArgumentParser(prog="python -m cod_doc.services.assist_service.protocol")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="exit 1, если блок разошёлся")
    mode.add_argument("--write", action="store_true", help="переписать блок схемы")
    args = parser.parse_args(argv)
    original = path.read_text(encoding="utf-8")
    fixed = _rewrite(original)
    if fixed == original:
        return 0
    if args.write:
        path.write_text(fixed, encoding="utf-8")
        print(path)
        return 0
    print(f"{path}: схема разошлась с кодом — python -m {parser.prog} --write", file=sys.stderr)
    return _EXIT_DRIFT


if __name__ == "__main__":
    sys.exit(run())
