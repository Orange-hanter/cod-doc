"""Число со словом в нужной форме для русских подписей веб-UI (WUI-026)."""

from __future__ import annotations

_FEW = (2, 3, 4)
_TEENS = range(11, 15)
_TEN = 10
_HUNDRED = 100


def ru_count(n: int, one: str, few: str, many: str) -> str:
    """``1 решение`` / ``2 решения`` / ``5 решений`` / ``11 решений``."""
    if n % _HUNDRED in _TEENS:
        word = many
    elif n % _TEN == 1:
        word = one
    elif n % _TEN in _FEW:
        word = few
    else:
        word = many
    return f"{n} {word}"
