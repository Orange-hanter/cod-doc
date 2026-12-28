"""Свой ли адрес у источника запроса: одно правило на гейты, согласие приложения и «назад».

Кука веб-сессии ходит с ``SameSite=Lax``, а соседние поддомены для браузера — тот же сайт:
запрос оттуда приходит с кукой вошедшего человека. Роль такую запись не остановит, её
отличает только источник (DEBT-112).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

from starlette.datastructures import URL

if TYPE_CHECKING:
    from urllib.parse import SplitResult

    from starlette.types import Scope

__all__ = ["is_foreign_write", "same_origin"]

_DEFAULT_PORTS: Final = {"http": 80, "https": 443}
#: ``Origin`` рукопожатия websocket — страница, поэтому ``wss`` сверяется как ``https``.
_PAGE_SCHEMES: Final = {"ws": "http", "wss": "https"}
_READ_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})


def same_origin(parts: SplitResult, url: URL) -> bool:
    """Схема, хост и порт совпадают без учёта регистра и с дефолтным портом."""
    scheme = parts.scheme.lower()
    own_scheme = url.scheme.lower()
    if scheme not in _DEFAULT_PORTS or scheme != _PAGE_SCHEMES.get(own_scheme, own_scheme):
        return False
    try:
        port = parts.port or _DEFAULT_PORTS[scheme]
        own_port = url.port or _DEFAULT_PORTS[scheme]
    except ValueError:  # порт не число или вне диапазона
        return False
    own_host = (url.hostname or "").lower()
    return bool(parts.hostname) and parts.hostname == own_host and port == own_port


def is_foreign_write(scope: Scope) -> bool:
    """Запись или websocket под кукой сессии, пришедшие не со своей страницы.

    Нет ``Origin`` — сверяется ``Referer``; нет обоих — отказ: браузер шлёт ``Origin`` с
    каждой записью, а скрипту нужен токен, а не кука человека. ``Origin: null`` (фрейм в
    песочнице, ``no-referrer``) — тоже чужой, и ``Referer`` его не оправдывает.
    """
    if scope["type"] == "http" and scope["method"] in _READ_METHODS:
        return False
    headers = {bytes(k): bytes(v).decode("latin-1") for k, v in scope.get("headers", [])}
    source = headers.get(b"origin", headers.get(b"referer", ""))
    try:
        return not same_origin(urlsplit(source), URL(scope=scope))
    except ValueError:  # адрес не разбирается
        return True
