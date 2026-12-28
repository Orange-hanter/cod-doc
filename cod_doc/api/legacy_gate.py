"""Гейт legacy ``/api/*``: токен или веб-сессия, дальше — правила веба (DEBT-108).

До него legacy JSON не закрывал никто: ``BearerGate`` держит ``/api/v1`` и
``/api/sync/v1``, ``SessionGate`` — страницы, а «наружу не выставляется» обещал только
Caddyfile. Второй домен веба без этого правила отдал весь ``/api`` в интернет.

- **Кто пришёл.** Есть ``Authorization`` — токен, как у ``/api/v1``. Нет — кукисессия
  веба: кнопки агента и форма нового проекта ходят сюда со страниц. Куку браузер
  приложит и к запросу с соседнего поддомена, поэтому запись и websocket под ней
  принимаются только со своего ``Origin``.
- **Что можно.** :func:`cod_doc.api.web_access.decide`: проект — участнику, запись —
  writer+, реестр, конфиг, агент и вебхуки — оператору узла.
- **Открыты** ``/api/health`` (проба контейнера, без данных проектов) и
  ``/api/webhook/github`` (проверяет подпись GitHub сам).
- **Хранилища доступа нет** — пропуск, как у ``BearerGate``: ноутбук работает без входа.
  Но при ``COD_DOC_REQUIRE_AUTH`` или включённом OIDC — 503.

``request_identity`` не привязывается: legacy-маршруты пишут от ``legacy_tasks.AUTHOR``,
и ``check_write`` отверг бы запись, право на которую уже проверено здесь.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

import anyio.to_thread

from cod_doc.api import web_access
from cod_doc.api.auth import (
    _HTTP_FORBIDDEN,
    _NO_STORE,
    BearerGate,
    _auth_required,
    _bearer,
    _client_ip,
    _Denial,
    _send_denial,
    is_web_protected_path,
)
from cod_doc.api.web_session import _cookie, _decide
from cod_doc.services import access_service, oidc_service

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker
    from starlette.types import ASGIApp, Receive, Scope, Send

    from cod_doc.services.request_identity import Identity

__all__ = ["OPEN_PATHS", "LegacyApiGate", "is_legacy_api_path"]

OPEN_PATHS: Final = frozenset({"/api/health", "/api/webhook/github"})


def is_legacy_api_path(path: str) -> bool:
    """Всё под ``/api``, кроме путей ``BearerGate`` и открытых: новый маршрут закрыт сразу."""
    under_api = path == "/api" or path.startswith("/api/")
    return under_api and path not in OPEN_PATHS and not is_web_protected_path(path)


class LegacyApiGate(BearerGate):
    """ASGI-middleware; лимиты и журнал отказов — от ``BearerGate``."""

    def __init__(self, app: ASGIApp) -> None:
        super().__init__(app, protected=is_legacy_api_path)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or not self.protected(scope["path"]):
            await self.app(scope, receive, send)
            return
        denial = await anyio.to_thread.run_sync(self._check, scope)
        if denial is not None:
            await _send_denial(send, denial, websocket=scope["type"] == "websocket")
            return
        await self.app(scope, receive, send)

    def _check(self, scope: Scope) -> _Denial | None:
        """``None`` — пропустить; отказ уже записан в журнал хранилища."""
        from cod_doc.config import Config

        oidc = oidc_service.oidc_configured(Config.load())
        factory = access_service.open_store(self.store_url)
        if factory is None:
            return _NO_STORE if oidc or _auth_required() else None
        ip = _client_ip(scope)
        session = _session_owner(factory, scope) if oidc and _bearer(scope) is None else None
        owner = session or self._admit(factory, scope, ip)
        if isinstance(owner, _Denial):
            return owner
        verdict: web_access.Verdict
        if session is not None and _is_foreign_write(scope):
            verdict = web_access.Deny("запись под веб-сессией — только со страниц cod-doc")
        else:
            verdict = _decide(owner, scope)
        if isinstance(verdict, web_access.Allow):
            return None
        denial = _Denial(
            _HTTP_FORBIDDEN,
            "SYNC-202",
            verdict.reason,
            token_label=owner.token_label,
            project=verdict.project,
        )
        self._record(factory, denial, ip, scope["path"])
        return denial


def _is_foreign_write(scope: Scope) -> bool:
    """Запись или websocket с чужого ``Origin``; без заголовка — не браузер."""
    if scope["type"] == "http" and scope["method"] in ("GET", "HEAD", "OPTIONS"):
        return False
    headers = {bytes(k): bytes(v).decode("latin-1") for k, v in scope.get("headers", [])}
    origin = headers.get(b"origin")
    return origin is not None and urlsplit(origin).netloc != headers.get(b"host")


def _session_owner(factory: sessionmaker[Session], scope: Scope) -> Identity | None:
    cookie = _cookie(scope, oidc_service.SESSION_COOKIE)
    if cookie is None:
        return None
    payload = oidc_service.read_session(oidc_service.session_key(factory), cookie)
    if payload is None:
        return None
    return oidc_service.session_identity(factory, str(payload.get("actor_uid", "")))
