"""Вход приложения-читалки (cod-doc-viewer) через Pocket ID, без ручного токена.

Отдельного клиента у провайдера нет: приложение открывает ``/auth/app`` в системном
браузере, личность подтверждает обычная кукисессия (её нет — ``/auth/oidc/login`` с
возвратом сюда).

1. ``GET /auth/app?challenge&state`` — страница «Разрешить чтение».
2. ``POST /auth/app`` — код на ``APP_CODE_TTL`` секунд и переход на ``coddocviewer://``.
3. ``POST /auth/app/token`` — код и PKCE-верификатор → токен только для чтения (``cdr_``).
4. ``POST /auth/app/revoke`` — выход: токен отзывает сам себя.

Страница согласия нужна, потому что схему ``coddocviewer`` может занять чужое
приложение: без неё живая сессия молча выдала бы ему код (RFC 8252 §8.6). Адрес
возврата зашит, из запроса не берётся.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Annotated, Final
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Form, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from cod_doc.api.auth import FAILURES_PER_WINDOW, RateLimiter, _client_ip
from cod_doc.api.deps import get_config
from cod_doc.api.web.errors import _same_origin
from cod_doc.api.web.templates_env import templates
from cod_doc.services import access_service, oidc_service

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.services.request_identity import Identity

router = APIRouter()

APP_REDIRECT: Final = "coddocviewer://auth"
#: base64url(SHA-256) без паддинга — ровно 43 символа (RFC 7636 §4.2).
_CHALLENGE: Final = re.compile(r"[A-Za-z0-9_-]{43}")
_STATE: Final = re.compile(r"[A-Za-z0-9_-]{16,128}")
#: Неудачных обменов кода с адреса за окно — дальше 429.
_FAILS = RateLimiter(FAILURES_PER_WINDOW)


class AppTokenRequest(BaseModel):
    code: str = Field(max_length=2048)
    verifier: str = Field(pattern=r"^[A-Za-z0-9._~-]{43,128}$")


class AppTokenResponse(BaseModel):
    token: str


def _refuse(request: Request, message: str) -> HTMLResponse:
    return templates.TemplateResponse(
        request, "auth_app.html", {"message": message}, status_code=403
    )


def _store() -> sessionmaker[Session] | None:
    """Хранилище доступа, если вход через OIDC включён; иначе ``None``."""
    return access_service.open_store() if oidc_service.oidc_configured(get_config()) else None


def _session_owner(request: Request, factory: sessionmaker[Session]) -> Identity | None:
    """Владелец живой кукисессии — ``/auth/*`` вне SessionGate, проверка своя."""
    cookie = request.cookies.get(oidc_service.SESSION_COOKIE)
    payload = oidc_service.read_session(oidc_service.session_key(factory), cookie)
    if payload is None:
        return None
    return oidc_service.session_identity(factory, str(payload.get("actor_uid", "")))


@router.get("/auth/app", response_class=HTMLResponse)
def app_login(request: Request, challenge: str = "", state: str = "") -> Response:
    """Страница согласия; без сессии — сначала вход через провайдера."""
    if not _CHALLENGE.fullmatch(challenge) or not _STATE.fullmatch(state):
        return _refuse(request, "Запрос приложения неполон. Начните вход в приложении заново.")
    factory = _store()
    if factory is None:
        return _refuse(request, "Вход через Pocket ID на этом сервере не включён.")
    owner = _session_owner(request, factory)
    if owner is None:
        back = "/auth/app?" + urlencode({"challenge": challenge, "state": state})
        return RedirectResponse(
            url="/auth/oidc/login?" + urlencode({"next": back}), status_code=303
        )
    page = templates.TemplateResponse(
        request,
        "auth_app.html",
        {"handle": owner.handle, "challenge": challenge, "state": state},
    )
    # Кнопку согласия нельзя показать в чужом фрейме.
    page.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    page.headers["Cache-Control"] = "no-store"
    return page


@router.post("/auth/app", response_class=HTMLResponse)
def app_consent(
    request: Request, challenge: Annotated[str, Form()], state: Annotated[str, Form()]
) -> Response:
    """Согласие получено: одноразовый переход в приложение с кодом."""
    # SameSite=Lax пускает куку с соседних поддоменов, поэтому сверяется и Origin.
    if not _same_origin(urlsplit(request.headers.get("origin", "")), request):
        return _refuse(request, "Запрос пришёл с другого сайта.")
    if not _CHALLENGE.fullmatch(challenge) or not _STATE.fullmatch(state):
        return _refuse(request, "Запрос приложения неполон. Начните вход в приложении заново.")
    factory = _store()
    owner = _session_owner(request, factory) if factory is not None else None
    if factory is None or owner is None:
        return _refuse(request, "Сессия истекла. Начните вход в приложении заново.")
    code = oidc_service.issue_app_code(
        oidc_service.session_key(factory), actor_uid=owner.actor_uid, challenge=challenge
    )
    return RedirectResponse(
        url=f"{APP_REDIRECT}?{urlencode({'code': code, 'state': state})}", status_code=303
    )


@router.post("/auth/app/token")
def app_token(request: Request, body: AppTokenRequest) -> AppTokenResponse:
    """Код + верификатор → токен чтения; отказ — 403, перебор — 429."""
    ip = _client_ip(request.scope)
    if (retry := _FAILS.retry_after(ip)) > 0:
        raise HTTPException(429, "слишком много попыток", headers={"Retry-After": str(retry)})
    factory = _store()
    if factory is None:
        raise HTTPException(404, "вход через Pocket ID не включён")
    token = oidc_service.redeem_app_code(factory, code=body.code, verifier=body.verifier)
    if token is None:
        _FAILS.hit(ip)
        oidc_service.journal_denied(factory, ip=ip, path="/auth/app/token")
        raise HTTPException(403, "код не принят или истёк")
    return AppTokenResponse(token=token)


@router.post("/auth/app/revoke", status_code=204)
def app_revoke(authorization: Annotated[str, Header()] = "") -> None:
    """Выход. Ответ один и тот же для живого и незнакомого токена."""
    factory = access_service.open_store()
    scheme, _, token = authorization.partition(" ")
    if factory is not None and scheme.lower() == "bearer":
        oidc_service.revoke_app_token(factory, token.strip())
