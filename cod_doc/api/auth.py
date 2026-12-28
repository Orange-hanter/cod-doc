"""Bearer-гейт: ``/api/v1``, ``/api/sync/v1`` и streamable-http MCP (RFC 29 §3.8, CLO-036).

Чистое ASGI-middleware, одно на обе поверхности: веб (``api/server.py``) и
MCP (``mcp/server.py``) оборачивают им своё приложение.

- **Хранилища доступа нет** (``access_service.open_store`` → ``None``) — гейт
  пропускает всё: локальные демоны ``:8801``/``:8802`` и ``cod-doc serve`` на
  ноутбуке работают как раньше. Файл проверяется на каждом запросе, поэтому
  ``cod-doc access init`` включает гейт без рестарта.
- **Хранилища нет, но ``COD_DOC_REQUIRE_AUTH=1``** — 503 ``SYNC-205`` на каждый защищённый
  путь: развёрнутый узел без хранилища закрыт, а не открыт.
- **Хранилище есть** — защищённому пути нужен ``Authorization: Bearer cdt_…``
  с любого адреса, включая loopback: за reverse proxy на том же хосте каждый
  запрос пришёл бы с ``127.0.0.1``, и исключение для loopback открыло бы всё.

Отказы — ``{"error": {"code", "message"}}`` (формат §10.9): нет или неверный
токен — 401 ``SYNC-201`` с ``WWW-Authenticate: Bearer``; не участник проекта
``/api/v1/projects/{slug}`` — 403 ``SYNC-202``; частота — 429 ``SYNC-204`` с
``Retry-After``. Каждый отказ пишет ``auth.denied`` в журнал хранилища; блок
по частоте — один раз на окно, иначе перебор раздувал бы журнал со скоростью
перебора.

Роль внутри MCP проверяют сервисы: гейт привязывает владельца токена к
контексту запроса (``services/request_identity``), ``session_factory`` тула
проверяет членство, ``activity_service.emit`` — запись и ``author``. Контекст
доходит до тула, потому что MCP идёт в режиме ``stateless_http``: каждый
запрос обрабатывается внутри своего ASGI-вызова.

**Адрес клиента** для частоты и журнала — ``X-Forwarded-For`` только от
доверенного прокси (loopback или сети из ``COD_DOC_TRUSTED_PROXIES``), иначе
адрес соединения: подделанный заголовок не должен уводить от лимита.
"""

from __future__ import annotations

import functools
import ipaddress
import json
import logging
import os
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

import anyio.to_thread

from cod_doc.services import request_identity

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.orm import Session, sessionmaker
    from starlette.types import ASGIApp, Receive, Scope, Send

    from cod_doc.services.request_identity import Identity

__all__ = [
    "BearerGate",
    "RateLimiter",
    "is_mcp_path",
    "is_web_protected_path",
]

#: Неудачных попыток аутентификации с адреса за окно — дальше 429.
FAILURES_PER_WINDOW: Final = 10
#: Запросов по одному токену за окно — дальше 429.
REQUESTS_PER_WINDOW: Final = 600
WINDOW_SECONDS: Final = 60.0
_HTTP_UNAUTHORIZED: Final = 401
_HTTP_FORBIDDEN: Final = 403
_HTTP_TOO_MANY: Final = 429
_PROJECT_PATH: Final = re.compile(r"^/api/v1/projects/(?P<slug>[^/]+)(?:/|$)")
_TRUSTED_PROXIES_ENV: Final = "COD_DOC_TRUSTED_PROXIES"
_log = logging.getLogger("cod_doc.api.auth")
#: Код закрытия websocket «policy violation» (RFC 6455 §7.4.1).
_WS_POLICY_VIOLATION: Final = 1008
_REQUIRE_AUTH_ENV: Final = "COD_DOC_REQUIRE_AUTH"
_HTTP_UNAVAILABLE: Final = 503
#: Размер журнала «уже записанных блоков», после которого он чистится от истёкших.
_LOGGED_SWEEP_AT: Final = 1024


def _auth_required() -> bool:
    """``COD_DOC_REQUIRE_AUTH=1`` — хранилище обязано быть: без него отказ, а не проход.

    Ставится на развёрнутом узле (``deploy/sync-remote``): без флага пропавший
    или не созданный ``access.db`` молча открыл бы ``/api/v1`` всем, кто
    дошёл через прокси.
    """
    return os.environ.get(_REQUIRE_AUTH_ENV, "").strip().lower() in {"1", "true", "yes"}


def is_web_protected_path(path: str) -> bool:
    """``/api/v1`` и ``/api/sync/v1``; прочий ``/api/*`` закрывает ``api/legacy_gate.py``."""
    return any(path == p or path.startswith(p + "/") for p in ("/api/v1", "/api/sync/v1"))


def is_mcp_path(path: str) -> bool:
    """В MCP-приложении под гейтом всё: кроме транспорта там ничего нет."""
    del path
    return True


@dataclass
class RateLimiter:
    """Скользящее окно в памяти процесса: ключ → отметки времени событий."""

    limit: int
    window: float = WINDOW_SECONDS
    _hits: defaultdict[str, deque[float]] = field(default_factory=lambda: defaultdict(deque))
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _swept: float = 0.0

    def _trim(self, key: str, now: float) -> deque[float]:
        self._sweep(now)
        hits = self._hits[key]
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        return hits

    def _sweep(self, now: float) -> None:
        """Раз в окно выкинуть ключи без событий в окне.

        Без этого каждый новый адрес перебора оставлял бы ключ навсегда, и
        ротация адресов росла бы памятью процесса без предела.
        """
        if now - self._swept < self.window:
            return
        self._swept = now
        stale = [k for k, hits in self._hits.items() if not hits or now - hits[-1] >= self.window]
        for key in stale:
            del self._hits[key]

    def __len__(self) -> int:
        return len(self._hits)

    def retry_after(self, key: str, now: float | None = None) -> int:
        """Сколько секунд ждать; ``0`` — лимит не исчерпан."""
        now = time.monotonic() if now is None else now
        with self._lock:
            hits = self._trim(key, now)
            if len(hits) < self.limit:
                if not hits:
                    del self._hits[key]
                return 0
            return max(1, int(self.window - (now - hits[0])) + 1)

    def hit(self, key: str, now: float | None = None) -> int:
        """Учесть событие; вернуть ``retry_after`` *до* учёта (``0`` — пропустить)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            hits = self._trim(key, now)
            if len(hits) >= self.limit:
                return max(1, int(self.window - (now - hits[0])) + 1)
            hits.append(now)
            return 0


@dataclass(frozen=True, slots=True)
class _Denial:
    status: int
    code: str
    message: str
    retry_after: int = 0
    token_label: str | None = None
    project: str | None = None


def _trusted_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    return _parse_networks(os.environ.get(_TRUSTED_PROXIES_ENV, ""))


@functools.cache
def _parse_networks(raw: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """Разбор списка сетей; кривая запись пропускается с предупреждением в лог.

    Опечатка в env не должна ронять 500 каждый защищённый запрос: пропущенная
    сеть значит лишь «XFF от неё не принимается» — безопасная сторона.
    """
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in (p.strip() for p in raw.split(",")):
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            _log.warning("%s: не сеть, пропущено: %r", _TRUSTED_PROXIES_ENV, part)
    return tuple(nets)


def _from_proxy(scope: Scope, header: bytes) -> str:
    """Значение ``X-Forwarded-*``, если запрос пришёл от доверенного прокси; иначе ``""``."""
    client = scope.get("client")
    try:
        peer = ipaddress.ip_address(str(client[0]) if client else "")
    except ValueError:
        return ""
    if not (peer.is_loopback or any(peer in net for net in _trusted_networks())):
        return ""
    for name, value in scope.get("headers", []):
        if name == header:
            # Правое значение дописал ближайший прокси — его и берём.
            forwarded: str = bytes(value).decode("latin-1")
            return forwarded.split(",")[-1].strip()
    return ""


def _client_ip(scope: Scope) -> str:
    client = scope.get("client")
    return _from_proxy(scope, b"x-forwarded-for") or (str(client[0]) if client else "")


class ForwardedProto:
    """Схема запроса — та, по которой его принял доверенный прокси (WRK-007).

    За Caddy приложение видит http, и по ``request.url.scheme`` cookie входа выходили без
    ``Secure``, а ``Referer`` своей же страницы считался чужим.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in ("http", "websocket"):
            proto = _from_proxy(scope, b"x-forwarded-proto").lower()
            if proto in ("http", "https"):
                if scope["type"] == "websocket":
                    proto = proto.replace("http", "ws")
                scope = {**scope, "scheme": proto}
        await self.app(scope, receive, send)


def _bearer(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"authorization":
            raw: str = bytes(value).decode("latin-1")
            scheme, _, token = raw.partition(" ")
            if scheme.lower() == "bearer" and token.strip():
                return token.strip()
            return None
    return None


async def _send_denial(send: Send, denial: _Denial, *, websocket: bool = False) -> None:
    if websocket:
        # До accept отказ websocket — только close; HTTP-ответ нарушил бы ASGI.
        await send({"type": "websocket.close", "code": _WS_POLICY_VIOLATION})
        return
    body = json.dumps(
        {"error": {"code": denial.code, "message": denial.message, "details": {}}},
        ensure_ascii=False,
    ).encode()
    headers = [
        (b"content-type", b"application/json; charset=utf-8"),
        (b"content-length", str(len(body)).encode()),
    ]
    if denial.status == _HTTP_UNAUTHORIZED:
        headers.append((b"www-authenticate", b'Bearer realm="cod-doc"'))
    if denial.retry_after:
        headers.append((b"retry-after", str(denial.retry_after).encode()))
    await send({"type": "http.response.start", "status": denial.status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


_HEALTHZ_PATH: Final = "/healthz"
_HEALTHZ_BODY: Final = b'{"ok":true}'


def _is_health_probe(scope: Scope) -> bool:
    return (
        scope["type"] == "http" and scope.get("method") == "GET" and scope["path"] == _HEALTHZ_PATH
    )


async def _send_ok(send: Send) -> None:
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(_HEALTHZ_BODY)).encode()),
    ]
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await send({"type": "http.response.body", "body": _HEALTHZ_BODY})


_NO_STORE: Final = _Denial(
    _HTTP_UNAVAILABLE,
    "SYNC-205",
    "хранилище доступа не инициализировано (COD_DOC_REQUIRE_AUTH): cod-doc access init",
)


class BearerGate:
    """ASGI-middleware гейта; ``protected(path)`` решает, какие пути закрыты.

    ``healthz=True`` отвечает на ``GET /healthz`` сам, без токена и без похода в
    приложение: проба контейнера не носит секрет, а прежний обход (``POST /mcp``,
    401 = «жив») писал отказ в лог каждые 30 с и считал живым и 503.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        protected: Callable[[str], bool],
        store_url: str | None = None,
        failures: RateLimiter | None = None,
        requests: RateLimiter | None = None,
        healthz: bool = False,
    ) -> None:
        self.app = app
        self.protected = protected
        self.store_url = store_url
        self.healthz = healthz
        # ``is None``, а не ``or``: у пустого лимитера ``len() == 0`` — он ложен.
        self.failures = RateLimiter(FAILURES_PER_WINDOW) if failures is None else failures
        self.requests = RateLimiter(REQUESTS_PER_WINDOW) if requests is None else requests
        self._logged: dict[str, float] = {}
        self._logged_lock = threading.Lock()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket") or not self.protected(scope["path"]):
            await self.app(scope, receive, send)
            return
        from cod_doc.services import access_service

        factory = await anyio.to_thread.run_sync(access_service.open_store, self.store_url)
        if self.healthz and _is_health_probe(scope):
            if factory is None and await self._store_required():
                await _send_denial(send, _NO_STORE)
            else:
                await _send_ok(send)
            return
        ws = scope["type"] == "websocket"
        if factory is None:
            if await self._store_required():
                await _send_denial(send, _NO_STORE, websocket=ws)
                return
            await self.app(scope, receive, send)
            return
        ip = _client_ip(scope)
        outcome = await anyio.to_thread.run_sync(self._admit, factory, scope, ip)
        if isinstance(outcome, _Denial):
            await _send_denial(send, outcome, websocket=ws)
            return
        denial = await self._serve(outcome, scope, receive, send)
        if denial is not None:
            # Запись отказа — вне привязки: журнал хранилища пишет сервер, а не
            # владелец токена, и проверка записи (check_write) его бы не пустила.
            await anyio.to_thread.run_sync(self._record, factory, denial, ip, scope["path"])
            await _send_denial(send, denial, websocket=ws)

    async def _store_required(self) -> bool:
        """Хранилища нет: закрыть путь (``True``) или пропустить, как на локальной машине."""
        return _auth_required()

    async def _serve(
        self, identity: Identity, scope: Scope, receive: Receive, send: Send
    ) -> _Denial | None:
        """Отдать запрос приложению под привязкой владельца; отказ — вернуть, не отправляя."""
        with request_identity.bind(identity):
            denial = await self._enter_project(scope["path"], identity)
            if denial is None:
                await self.app(scope, receive, send)
        return denial

    def _admit(self, factory: sessionmaker[Session], scope: Scope, ip: str) -> Identity | _Denial:
        """Аутентификация (в потоке: SQLite синхронный). Отказ уже записан в журнал."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import access_service

        path = scope["path"]
        with transactional(factory) as session:
            blocked = self.failures.retry_after(ip)
            if blocked:
                if self._first_block(ip):
                    access_service.record_denied(session, code="SYNC-204", ip=ip, path=path)
                return _Denial(
                    _HTTP_TOO_MANY, "SYNC-204", "слишком много неудачных попыток", blocked
                )
            token = _bearer(scope)
            identity = access_service.authenticate(session, token) if token else None
            if identity is None:
                self.failures.hit(ip)
                access_service.record_denied(session, code="SYNC-201", ip=ip, path=path)
                message = (
                    "нужен Authorization: Bearer <токен>" if token is None else "токен не принят"
                )
                return _Denial(_HTTP_UNAUTHORIZED, "SYNC-201", message)
            limited = self.requests.hit(identity.actor_uid + ":" + identity.token_label)
            if limited:
                if self._first_block(identity.actor_uid + ":" + identity.token_label):
                    access_service.record_denied(
                        session, code="SYNC-204", ip=ip, path=path, token_label=identity.token_label
                    )
                return _Denial(
                    _HTTP_TOO_MANY,
                    "SYNC-204",
                    "превышена частота запросов",
                    limited,
                    token_label=identity.token_label,
                )
        return identity

    def _first_block(self, key: str) -> bool:
        """Первый отказ по частоте для ключа за окно — его и пишем в журнал."""
        now = time.monotonic()
        with self._logged_lock:
            if len(self._logged) > _LOGGED_SWEEP_AT:
                self._logged = {k: t for k, t in self._logged.items() if now - t < WINDOW_SECONDS}
            last = self._logged.get(key)
            if last is not None and now - last < WINDOW_SECONDS:
                return False
            self._logged[key] = now
            return True

    async def _enter_project(self, path: str, identity: Identity) -> _Denial | None:
        match = _PROJECT_PATH.match(path)
        if match is None:
            return None
        slug = match.group("slug")
        from cod_doc.services import access_service

        uid = await anyio.to_thread.run_sync(access_service.project_uid_for_slug, slug)
        try:
            request_identity.enter_project(uid, slug)
        except request_identity.AccessDeniedError as exc:
            return _Denial(
                _HTTP_FORBIDDEN,
                "SYNC-202",
                str(exc),
                token_label=identity.token_label,
                project=slug,
            )
        return None

    @staticmethod
    def _record(factory: sessionmaker[Session], denial: _Denial, ip: str, path: str) -> None:
        from cod_doc.infra.db import transactional
        from cod_doc.services import access_service

        with transactional(factory) as session:
            access_service.record_denied(
                session,
                code=denial.code,
                ip=ip,
                path=path,
                token_label=denial.token_label,
                project=denial.project,
            )
