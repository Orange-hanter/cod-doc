"""Ответы-``TypedDict``: необязательный ключ остаётся необязательным.

Своя модель FastMCP читает ``__required_keys__``, где ``NotRequired`` из строковой
аннотации (``from __future__ import annotations``) не виден — ответ без такого ключа
отклоняется; а увиденный ``NotRequired`` дампится как ``null``. pydantic разбирает
сам ``TypedDict`` верно, поэтому модель и схему строим им.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, get_type_hints, is_typeddict

from pydantic import RootModel, create_model

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP


def use_pydantic_typeddicts(mcp: FastMCP) -> None:
    """Подменить выходные модели тулов, чья аннотация возврата — ``TypedDict``."""
    for tool in mcp._tool_manager._tools.values():
        meta = tool.fn_metadata
        if meta.output_model is None or meta.wrap_output:
            continue
        annotation = get_type_hints(tool.fn).get("return")
        if annotation is None or not is_typeddict(annotation):
            continue
        meta.output_model = create_model(
            meta.output_model.__name__, __base__=RootModel[object], root=(annotation, ...)
        )
        meta.output_schema = meta.output_model.model_json_schema()
