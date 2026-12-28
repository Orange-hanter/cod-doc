"""Гейт legacy ``/api/*``: Bearer-токен или кукисессия веба (DEBT-108).

Под ним весь ``/api``, кроме путей ``api/auth.py`` (``/api/v1``, ``/api/sync/v1``),
пробы ``/api/health`` и ``/api/webhook/github``, где отправителя проверяет подпись.

- **Кто.** ``Authorization: Bearer`` — как в :class:`~cod_doc.api.auth.BearerGate`, с его
  лимитами и журналом. Без токена — кука OIDC-сессии: legacy-маршруты зовут кнопки
  самого веба (``/api/daemon/*``, ``/api/projects``).
- **Куда.** Решает :func:`cod_doc.api.web_access.decide`, как для страниц: проект — участнику,
  запись — ``writer`` и выше, маршруты узла — оператору.
- **Чужой сайт.** Запись по куке требует ``Origin`` этого же хоста: ``SameSite=Lax``
  пропускает куку с соседних поддоменов.
- **Хранилища доступа нет** — пропуск, как у BearerGate. Но если настроен вход через OIDC
  или стоит ``COD_DOC_REQUIRE_AUTH=1`` — 503: такой узел без хранилища закрыт.

``request_identity`` не привязывается: прогон агента пишет от своего имени, и
``check_write`` отверг бы его. Личность лежит в ``scope["state"]["web_identity"]`` —
маршруты задач берут из неё ``author``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final
from urllib.parse import urlsplit

import anyio.to_thread

from cod_doc.api import web_access
from cod_doc.api.auth import BearerGate, _bearer, _Denial, is_web_protected_path
from cod_doc.api.web_session import _cookie, _decide
from cod_doc.services import oidc_service

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker
    from starlette.types import Receive, Scope, Send

    from cod_doc.services.request_identity import Identity

__all__ = ["LegacyApiGate", "is_legacy_api_path"]

#: Проба контейнера и вебхук со своей подписью.
_OPEN_PATHS: Final = frozenset({"/api/health", "/api/webhook/github"})
_READ_METHODS: Final = frozenset({"GET", "HEAD", "OPTIONS"})
_HTTP_FORBIDDEN: Final = 403


def is_legacy_api_path(path: str) -> bool:
    """``/api/*`` вне Bearer-гейта; новый маршрут закрыт, пока его не внесли в ``_OPEN_PATHS``."""
    return (
        (path == "/api" or path.startswith("/api/"))
        and path not in _OPEN_PATHS
        and not is_web_protected_path(path)
    )


def _oidc_on() -> bool:
    from cod_doc.config import Config

    return oidc_service.oidc_configured(Config.load())


def _header(scope: Scope, name: bytes) -> str:
    for key, value in scope.get("headers", []):
        if key == name:
            raw: str = bytes(value).decode("latin-1")
            return raw
    return ""


def _foreign_write(scope: Scope) -> bool:
    """Запись (или websocket), чей ``Origin`` — не этот хост; без заголовка — тоже отказ."""
    if scope["type"] == "http" and str(scope["method"]).upper() in _READ_METHODS:
        return False
    try:
        origin = urlsplit(_header(scope, b"origin")).netloc.lower()
    except ValueError:  # кривой IPv6 в заголовке
        return True
    return not origin or origin != _header(scope, b"host").lower()


class LegacyApiGate(BearerGate):
    """``BearerGate``, который принимает и кукисессию, а доступ решает по ``web_access``."""

    async def _store_required(self) -> bool:
        return await super()._store_required() or await anyio.to_thread.run_sync(_oidc_on)

    def _admit(self, factory: sessionmaker[Session], scope: Scope, ip: str) -> Identity | _Denial:
        if _bearer(scope) is None:
            identity = self._session_owner(factory, scope)
            if identity is not None:
                if _foreign_write(scope):
                    denial = _Denial(
                        _HTTP_FORBIDDEN,
                        "SYNC-202",
                        "запрос пришёл с другого сайта",
                        token_label=identity.token_label,
                    )
                    self._record(factory, denial, ip, scope["path"])
                    return denial
                return identity
        return super()._admit(factory, scope, ip)

    @staticmethod
    def _session_owner(factory: sessionmaker[Session], scope: Scope) -> Identity | None:
        cookie = _cookie(scope, oidc_service.SESSION_COOKIE)
        if cookie is None or not _oidc_on():
            return None
        payload = oidc_service.read_session(oidc_service.session_key(factory), cookie)
        if payload is None:
            return None
        return oidc_service.session_identity(factory, str(payload.get("actor_uid", "")))

    async def _serve(
        self, identity: Identity, scope: Scope, receive: Receive, send: Send
    ) -> _Denial | None:
        verdict = await anyio.to_thread.run_sync(_decide, identity, scope)
        if isinstance(verdict, web_access.Deny):
            return _Denial(
                _HTTP_FORBIDDEN,
                "SYNC-202",
                verdict.reason,
                token_label=identity.token_label,
                project=verdict.project,
            )
        scope.setdefault("state", {})["web_identity"] = identity
        await self.app(scope, receive, send)
        return None
