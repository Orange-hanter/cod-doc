"""OIDC веб-логина: вход в веб через внешний провайдер (Pocket ID, миграция 0056).

Провайдер отвечает за пасскей-церемонию, здесь — только authorization code
flow: discovery → authorize (PKCE S256 + state) → обмен кода → userinfo.
Токены получаем напрямую по TLS от token endpoint, поэтому подпись id_token
локально не проверяем и JWT-библиотека не нужна; личность — ``sub`` из
userinfo.

**Привязка** — ``actor.oidc_sub`` в хранилище доступа (`access_service.oidc_link`):
логин без неё — отказ, регистрации нет. Ключ подписи сессии — 32 случайных
байта в ``oidc_meta`` того же хранилища (файл chmod 600), генерируется при
первом входе.

Фича выключена, пока ``oidc_issuer`` пуст (`oidc_configured`): гейт пропускает
всё, маршруты редиректят на ``/`` — веб как до 0056. Сеть (discovery/обмен/
userinfo) — только эти три функции: их и патчит тест вместо HTTP-моков.

Все параметры входа передаются между запросами короткоживущими куками —
state, PKCE-verifier и ``next`` серверного state-хранилища нет.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import TYPE_CHECKING, Final
from urllib.parse import urlencode

import httpx
from sqlalchemy.exc import IntegrityError

from cod_doc.infra.models import OidcMetaModel

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.config import Config
    from cod_doc.domain.json_types import JsonObject
    from cod_doc.services.request_identity import Identity

__all__ = [
    "APP_CODE_TTL",
    "LOGIN_TTL",
    "NEXT_COOKIE",
    "SESSION_COOKIE",
    "SESSION_TTL",
    "STATE_COOKIE",
    "VERIFIER_COOKIE",
    "OidcError",
    "authorize_url",
    "discover",
    "exchange_code",
    "fetch_userinfo",
    "issue_app_code",
    "issue_session_value",
    "journal_denied",
    "login_with_store",
    "make_state",
    "oidc_configured",
    "pkce_pair",
    "read_session",
    "redeem_app_code",
    "revoke_app_token",
    "session_actor_alive",
    "session_identity",
    "session_key",
]

#: Имя кукисессии; payload + HMAC-SHA256 (стиль подписи webhooks).
SESSION_COOKIE: Final = "cod_doc_session"
STATE_COOKIE: Final = "cod_doc_oidc_state"
VERIFIER_COOKIE: Final = "cod_doc_oidc_verifier"
NEXT_COOKIE: Final = "cod_doc_oidc_next"
#: Сессия — рабочий день; дальше — повторный вход через пасскей.
SESSION_TTL: Final = 12 * 3600
#: State/verifier/next живут одну попытку логина.
LOGIN_TTL: Final = 600
#: Код входа приложения живёт от перехода по схеме до обмена на токен.
APP_CODE_TTL: Final = 60
#: ``label`` токенов, выданных входом приложения (видна в ``cod-doc token list``).
_APP_LABEL: Final = "cod-doc-viewer"
#: OIDC-скоупы: ``sub`` и читаемое имя (preferred_username/email) для шапки.
_SCOPES: Final = "openid profile email"
_SESSION_KEY_NAME: Final = "session_key"
_KEY_BYTES: Final = 32
_HTTP_OK: Final = 200
#: Discovery-кэш: url → (monotonic-время, документ). Провайдер меняет документ
#: редко; TTL держит и login, и callback одного входа в одном снимке.
_DISCOVERY_TTL: Final = 600.0
_DISCOVERY_CACHE: dict[str, tuple[float, JsonObject]] = {}


class OidcError(ValueError):
    """Сбой флоу: провайдер недоступен, код не обменян, конфиг неполон."""


def oidc_configured(cfg: Config) -> bool:
    """Issuer, client_id и secret заданы — гейт и маршруты включаются."""
    return bool(cfg.oidc_issuer and cfg.oidc_client_id and cfg.oidc_client_secret)


def _json_body(response: httpx.Response, *, what: str) -> JsonObject:
    """Тело ответа как JSON-объект; провайдеру и прокси можно отдать HTML/пустоту.

    502 от прокси перед Pocket ID не должен превращаться в необработанный
    JSONDecodeError на пути логина — это ``OidcError`` и страница ошибки.
    """
    try:
        body: object = response.json()
    except ValueError as exc:  # JSONDecodeError — его подкласс
        msg = f"{what}: HTTP {response.status_code}, тело не JSON"
        raise OidcError(msg) from exc
    if not isinstance(body, dict):
        msg = f"{what}: HTTP {response.status_code}, тело — не JSON-объект"
        raise OidcError(msg)
    return body


def discover(cfg: Config) -> JsonObject:
    """Документ ``/.well-known/openid-configuration`` провайдера.

    Кэш на TTL: логин ходит в discovery дважды (login и callback), а меняется
    документ у провайдера редко (ревью #282, раунд 4).
    """
    url = cfg.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration"
    now = time.monotonic()
    hit = _DISCOVERY_CACHE.get(url)
    if hit is not None and now - hit[0] < _DISCOVERY_TTL:
        return hit[1]
    try:
        response = httpx.get(url, timeout=10)
    except httpx.HTTPError as exc:
        msg = f"провайдер недоступен: {url}: {type(exc).__name__}"
        raise OidcError(msg) from exc
    if response.status_code != _HTTP_OK:
        msg = f"discovery {url}: HTTP {response.status_code}"
        raise OidcError(msg)
    doc = _json_body(response, what="discovery")
    _DISCOVERY_CACHE[url] = (now, doc)
    return doc


def authorize_url(cfg: Config, discovery: JsonObject, *, state: str, challenge: str) -> str:
    """URL провайдера, на который редиректит ``/auth/oidc/login``."""
    endpoint = discovery.get("authorization_endpoint")
    if not endpoint:
        msg = "в discovery нет authorization_endpoint"
        raise OidcError(msg)
    redirect_uri = cfg.oidc_redirect_uri.strip()
    if not redirect_uri:
        msg = "COD_DOC_OIDC_REDIRECT_URI обязателен: полный URL /auth/oidc/callback, известный провайдеру"
        raise OidcError(msg)
    params = {
        "response_type": "code",
        "client_id": cfg.oidc_client_id,
        "redirect_uri": redirect_uri,
        "scope": _SCOPES,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return str(endpoint) + "?" + urlencode(params)


def exchange_code(cfg: Config, discovery: JsonObject, *, code: str, verifier: str) -> str:
    """Обменять код авторизации на токены; вернуть ``access_token``.

    Клиентская пара — HTTP Basic (client_secret_basic); провайдер по
    сертификации обязан её принимать.
    """
    endpoint = discovery.get("token_endpoint")
    if not endpoint:
        msg = "в discovery нет token_endpoint"
        raise OidcError(msg)
    try:
        response = httpx.post(
            str(endpoint),
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": cfg.oidc_redirect_uri.strip(),
                # PKCE S256 (RFC 7636 §4.6): без верификатора провайдер
                # отвергнет обмен — grant был выдан под challenge.
                "code_verifier": verifier,
            },
            auth=(cfg.oidc_client_id, cfg.oidc_client_secret),
            timeout=10,
        )
    except httpx.HTTPError as exc:
        msg = f"token endpoint недоступен: {type(exc).__name__}"
        raise OidcError(msg) from exc
    if response.status_code != _HTTP_OK:
        # Тело отказа — что угодно: HTML прокси, JSON-массив, пустота.
        try:
            body: object = response.json()
        except ValueError:
            body = None
        detail = (
            body.get("error", response.status_code)
            if isinstance(body, dict)
            else response.status_code
        )
        msg = f"обмен кода не удался: {detail}"
        raise OidcError(msg)
    raw_token = _json_body(response, what="token endpoint").get("access_token")
    # Не-строка (число, объект) — кривой провайдер, а не токен (ревью #282, раунд 5).
    if not isinstance(raw_token, str) or not raw_token:
        msg = "в ответе token endpoint нет access_token"
        raise OidcError(msg)
    return raw_token


def fetch_userinfo(discovery: JsonObject, access_token: str) -> JsonObject:
    """Claims по ``access_token``; ``sub`` обязателен."""
    endpoint = discovery.get("userinfo_endpoint")
    if not endpoint:
        msg = "в discovery нет userinfo_endpoint"
        raise OidcError(msg)
    try:
        response = httpx.get(
            str(endpoint), headers={"Authorization": "Bearer " + access_token}, timeout=10
        )
    except httpx.HTTPError as exc:
        msg = f"userinfo недоступен: {type(exc).__name__}"
        raise OidcError(msg) from exc
    if response.status_code != _HTTP_OK:
        msg = f"userinfo: HTTP {response.status_code}"
        raise OidcError(msg)
    claims = _json_body(response, what="userinfo")
    if not claims.get("sub"):
        msg = "в userinfo нет sub"
        raise OidcError(msg)
    return claims


# --- PKCE и state -------------------------------------------------------------


def make_state() -> str:
    """Одноразовый анти-CSRF маркер; сверяется кукой на callback."""
    return secrets.token_urlsafe(32)


def pkce_pair() -> tuple[str, str]:
    """PKCE S256: ``(verifier, challenge)`` (RFC 7636 §4.2/§4.3)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


# --- кукисессия ---------------------------------------------------------------


def _b64decode(data: str) -> bytes:
    """urlsafe-декод без паддинга: выпущенная кука срезала ``=``."""
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def issue_session_value(key: bytes, *, actor_uid: str, handle: str) -> str:
    """Значение кукисессии: подписанный payload со сроком ``SESSION_TTL``."""
    return _sign(
        key, {"actor_uid": actor_uid, "handle": handle, "exp": int(time.time()) + SESSION_TTL}
    )


def _sign(key: bytes, body: JsonObject) -> str:
    """``payload_b64.sig_b64``: подпись — HMAC-SHA256 ключа по байтам payload."""
    payload = base64.urlsafe_b64encode(
        json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()
    ).rstrip(b"=")
    sig = hmac.new(key, payload, hashlib.sha256).digest()
    return (
        payload.decode("ascii") + "." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    )


def read_session(key: bytes, value: str | None) -> JsonObject | None:
    """Кука → payload; ``None`` — нет, битая подпись или истёкшая.

    Кука — клиентский вход: не-ASCII в ней не должен бросать
    ``UnicodeEncodeError`` (его подкласс) наружу и давать 500 на каждый
    запрос, а молча считаться «нет сессии».
    """
    if not value or "." not in value:
        return None
    payload_b64, _, sig_b64 = value.rpartition(".")
    try:
        expected = hmac.new(key, payload_b64.encode("ascii"), hashlib.sha256).digest()
        sig = _b64decode(sig_b64)
    except ValueError:  # UnicodeEncodeError, binascii.Error — битая кука
        return None
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        payload: object = json.loads(_b64decode(payload_b64))
    except ValueError:  # JSONDecodeError и binascii.Error — оба его подклассы
        return None
    # JSON может быть невалидной формы: null, число, массив — не сессия.
    if not isinstance(payload, dict):
        return None
    exp = payload.get("exp")
    if not isinstance(exp, int) or exp < time.time():
        return None
    return payload


# --- вход приложения -----------------------------------------------------------
# Приложение (cod-doc-viewer) — публичный клиент: секрета у него нет, а его URL-схему
# может занять чужое приложение. Поэтому код привязан к PKCE-challenge (RFC 8252 §8.1).


def _app_key(key: bytes) -> bytes:
    """Отдельный ключ кодов: код не сойдёт за кукисессию, а кука — за код."""
    return hmac.new(key, b"cod-doc:app-code", hashlib.sha256).digest()


def issue_app_code(key: bytes, *, actor_uid: str, challenge: str) -> str:
    """Код для обмена на токен чтения; годен ``APP_CODE_TTL`` секунд."""
    body: JsonObject = {
        "actor_uid": actor_uid,
        "challenge": challenge,
        "exp": int(time.time()) + APP_CODE_TTL,
    }
    return _sign(_app_key(key), body)


def redeem_app_code(factory: sessionmaker[Session], *, code: str, verifier: str) -> str | None:
    """Код и PKCE-верификатор → токен только для чтения; ``None`` — отказ.

    Актёр сверяется заново: отключённый или отвязанный за минуту жизни кода токена
    не получит.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import access_service

    payload = read_session(_app_key(session_key(factory)), code)
    if payload is None:
        return None
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=")
    if not hmac.compare_digest(challenge, str(payload.get("challenge", "")).encode()):
        return None
    with transactional(factory) as session:
        identity = access_service.identity_for_session(session, str(payload.get("actor_uid", "")))
        if identity is None:
            return None
        return access_service.create_token(
            session,
            handle=identity.handle,
            label=_APP_LABEL,
            author=f"{identity.kind}:{identity.handle}",
            read_only=True,
        ).token


def revoke_app_token(factory: sessionmaker[Session], token: str) -> bool:
    """Выход из приложения: отозвать его токен чтения."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import access_service

    with transactional(factory) as session:
        return access_service.revoke_read_token(session, token)


# --- ключ подписи -------------------------------------------------------------


def session_key(factory: sessionmaker[Session]) -> bytes:
    """Ключ подписи кукисессии из ``oidc_meta``; генерируется при первом входе.

    Хранилище обязано быть: гейт при ``factory is None`` закрывает узел сам
    (SYNC-205), а не зовёт сюда. Гонка первых входов (get-then-add, ревью #282
    раунд 4) решается PK: проигравший перечитывает ключ победителя.
    """
    with factory() as session:
        row = session.get(OidcMetaModel, _SESSION_KEY_NAME)
        if row is not None:
            return bytes.fromhex(row.value)
        key = secrets.token_bytes(_KEY_BYTES)
        session.add(OidcMetaModel(key=_SESSION_KEY_NAME, value=key.hex()))
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
            row = session.get(OidcMetaModel, _SESSION_KEY_NAME)
            if row is None:  # pragma: no cover — INSERT проигран, но строки нет
                raise
            return bytes.fromhex(row.value)
        return key


def session_actor_alive(factory: sessionmaker[Session], actor_uid: str) -> bool:
    """Жив ли актёр сессии: существует, не отключён, привязка на месте.

    Ревью #282, раунд 4 (F3 аудита): stateless-кука сама не отзывается —
    гейт сверяет актёра на каждый запрос, и ``actor disable``/``oidc unlink``
    закрывают веб-вход сразу, не дожидаясь TTL.
    """
    from cod_doc.infra.models import ActorModel

    with factory() as session:
        actor = session.get(ActorModel, actor_uid)
        return actor is not None and not actor.disabled and actor.oidc_sub is not None


def session_identity(factory: sessionmaker[Session], actor_uid: str) -> Identity | None:
    """Владелец сессии с ролями по проектам; ``None`` — сессия мертва (F1+F3)."""
    from cod_doc.services import access_service

    with factory() as session:
        return access_service.identity_for_session(session, actor_uid)


# --- транзакционные обёртки для маршрута ---------------------------------------
# Веб-слой не импортирует ``cod_doc.infra`` (WEB-040): здесь — открытие
# транзакции и журнал, маршруту остаётся только open_store.


def login_with_store(factory: sessionmaker[Session], *, sub: str, ip: str) -> Identity | None:
    """``authenticate_by_sub`` + ``access.login`` одной транзакцией; ``None`` — не пускать."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import access_service

    with transactional(factory) as session:
        identity = access_service.authenticate_by_sub(session, sub)
        if identity is None:
            return None
        access_service.record_login(session, handle=identity.handle, ip=ip)
    return identity


def journal_denied(factory: sessionmaker[Session], *, ip: str, path: str) -> None:
    """``auth.denied`` SYNC-201 о неудачном логине — отдельной транзакцией."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import access_service

    with transactional(factory) as session:
        access_service.record_denied(session, code="SYNC-201", ip=ip, path=path)
