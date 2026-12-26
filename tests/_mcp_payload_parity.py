"""Ответ MCP-тула доходит до клиента целиком (DEBT-082).

FastMCP собирает ``structuredContent`` по аннотации возврата: ключ, которого нет в
``TypedDict``, молча выпадает, а в текстовом блоке остаётся. Здесь каждый вызов тула
из любого теста сверяет обе формы, поэтому забытый ключ роняет тест этого тула.
"""

from __future__ import annotations

import functools
import inspect
import sys
from typing import Any

from pydantic_core import to_jsonable_python

_CHECKED = "_payload_parity_checked"


def _check(tool: Any, result: Any) -> None:
    meta = tool.fn_metadata
    if meta.output_schema is None:
        return
    _, structured = meta.convert_result(result)
    sent = to_jsonable_python({"result": result} if meta.wrap_output else result)
    assert structured == sent, f"{tool.name}: structuredContent расходится с ответом тула"


def _wrap(tool: Any) -> None:
    fn = tool.fn
    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def checked(*args: Any, **kwargs: Any) -> Any:
            result = await fn(*args, **kwargs)
            _check(tool, result)
            return result
    else:

        @functools.wraps(fn)
        def checked(*args: Any, **kwargs: Any) -> Any:
            result = fn(*args, **kwargs)
            _check(tool, result)
            return result

    setattr(checked, _CHECKED, True)
    tool.fn = checked


def install() -> None:
    """Обернуть тулы, если сервер уже импортирован: сам импорт стоит больше секунды."""
    server = sys.modules.get("cod_doc.mcp.server")
    if server is None:
        return
    for tool in server.mcp._tool_manager._tools.values():
        if not hasattr(tool.fn, _CHECKED):
            _wrap(tool)
