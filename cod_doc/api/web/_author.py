"""Автор веб-записи — один на все страницы (ASI-039)."""

from __future__ import annotations

from fastapi import Request

#: Автор веб-записи без OIDC-сессии (локальный ``cod-doc serve``).
AUTHOR = "human:web"


def web_author(request: Request) -> str:
    """Автор записи: владелец OIDC-сессии (``human:<handle>``), иначе ``human:web``.

    Ответы и решения участников должны быть подписаны ими, а не общим
    веб-автором: иначе в журнале и в ревизии не видно, кто это сделал.
    """
    handle = getattr(request.state, "web_handle", "")
    return f"human:{handle}" if handle else AUTHOR
