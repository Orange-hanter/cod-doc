"""Под токеном автор по умолчанию — владелец токена (CLO-054).

У большинства пишущих тулов ``author`` по умолчанию — ``mcp`` или ``agent``. Под Bearer-токеном
``request_identity.check_write`` такого автора отклоняет (SYNC-202), и вызов без ``author``
на удалённом узле не работал. Подмена стоит в одном месте — на функции тула, до сервиса:
через неё идут и ``tools/call``, и ``tool_call_safe``.
"""

from __future__ import annotations

import functools
from typing import TYPE_CHECKING

from cod_doc.services import request_identity

if TYPE_CHECKING:
    from collections.abc import Callable

    from mcp.server.fastmcp import FastMCP


#: Параметры, которыми тул называет автора записи.
_PARAMS = ("author", "cancelled_by")


def _named[R](fn: Callable[..., R], param: str, default: str) -> Callable[..., R]:
    @functools.wraps(fn)
    def run(*args: object, **kwargs: object) -> R:
        author = kwargs.get(param, default)
        if isinstance(author, str):
            kwargs[param] = request_identity.own_author(author)
        return fn(*args, **kwargs)

    return run


def use_token_author(mcp: FastMCP) -> None:
    """Обернуть тулы, чей автор по умолчанию никого не называет.

    Тулы со своим именованным автором (``agent:curator``) и с обязательным ``author``
    остаются как есть.
    """
    for tool in mcp._tool_manager._tools.values():
        for param in _PARAMS:
            default = tool.parameters["properties"].get(param, {}).get("default")
            if default in request_identity.UNNAMED_AUTHORS:
                tool.fn = _named(tool.fn, param, default)
