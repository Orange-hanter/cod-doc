"""Ответы-``TypedDict``: необязательный ключ остаётся необязательным, схема — компактной.

Своя модель FastMCP читает ``__required_keys__``, где ``NotRequired`` из строковой
аннотации (``from __future__ import annotations``) не виден — ответ без такого ключа
отклоняется; а увиденный ``NotRequired`` дампится как ``null``. pydantic разбирает
сам ``TypedDict`` верно, поэтому модель и схему строим им.
"""

from __future__ import annotations

import inspect
from typing import TYPE_CHECKING, is_typeddict

from pydantic import RootModel, create_model

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

#: Ключи схемы, чьи значения — словари «имя → схема»: имена трогать нельзя.
_NAMED = frozenset({"properties", "$defs"})
_NOISE = frozenset({"title", "description"})


def _compact(node: object) -> object:
    """Без ``title``/``description``: проверке не нужны, а занимают треть схемы."""
    if isinstance(node, list):
        return [_compact(item) for item in node]
    if not isinstance(node, dict):
        return node
    return {
        key: {name: _compact(schema) for name, schema in value.items()}
        if key in _NAMED
        else _compact(value)
        for key, value in node.items()
        if key not in _NOISE
    }


def _output_schema(schema: dict[str, object]) -> dict[str, object]:
    """Схема с ``type: object`` в корне — иначе клиент MCP отвергнет весь ``tools/list``."""
    defs = schema.get("$defs")
    ref = schema.get("$ref")
    if isinstance(ref, str) and isinstance(defs, dict):
        schema = {**defs[ref.rsplit("/", 1)[1]], "$defs": defs}
    compact = _compact(schema)
    assert isinstance(compact, dict)
    return compact


def use_pydantic_typeddicts(mcp: FastMCP) -> None:
    """Подменить выходные модели тулов, чья аннотация возврата — ``TypedDict``."""
    for tool in mcp._tool_manager._tools.values():
        meta = tool.fn_metadata
        if meta.output_model is None or meta.output_schema is None:
            continue
        # Сигнатура, а не ``__annotations__``: её читает и FastMCP, и декоратор вправе
        # сменить в ней возврат (``assist_*`` отдают либо ответ, либо конверт ошибки).
        annotation = inspect.signature(tool.fn, eval_str=True).return_annotation
        if not meta.wrap_output and is_typeddict(annotation):
            meta.output_model = create_model(
                meta.output_model.__name__, __base__=RootModel[object], root=(annotation, ...)
            )
            meta.output_schema = meta.output_model.model_json_schema()
        meta.output_schema = _output_schema(meta.output_schema)
