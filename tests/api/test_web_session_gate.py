"""0056: SessionGate — веб за OIDC-логином (Pocket ID).

Сеть патчится на границе `oidc_service` (house style — без HTTP-моков):
`discover`/`exchange_code`/`fetch_userinfo` подменяются monkeypatch'ем, всё
остальное — настоящий флоу через TestClient с куками.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI, Request, WebSocket
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from cod_doc.infra.db import transactional
from cod_doc.infra.models import ActivityEventModel
from cod_doc.services import access_service as acc
from cod_doc.services import oidc_service

if TYPE_CHECKING:
    from collections.abc import Iterator, MutableMapping

    from cod_doc.config import Config

ADMIN = "human:root"
BASE = "https://cod-doc.example.dev"
LINKED_SUB = "sub-alice-1"
_IDP_DISCOVERY = {
    "authorization_endpoint": "https://idp.example/authorize",
    "token_endpoint": "https://idp.example/token",
    "userinfo_endpoint": "https://idp.example/userinfo",
}


@pytest.fixture(autouse=True)
def _reset_login_limiter() -> Iterator[None]:
    """Модульное состояние между тестами: лимитер логина, кэш гейта, discovery."""
    from cod_doc.api.web.pages import auth as auth_page
    from cod_doc.api.web_session import _GATE_CACHE

    auth_page._FAILS._hits.clear()
    _GATE_CACHE.clear()
    oidc_service._DISCOVERY_CACHE.clear()
    yield
    auth_page._FAILS._hits.clear()
    _GATE_CACHE.clear()
    oidc_service._DISCOVERY_CACHE.clear()


@pytest.fixture
def store() -> Iterator[None]:
    acc.init_store()
    yield
    acc._ENGINES.clear()


@pytest.fixture
def oidc_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COD_DOC_OIDC_ISSUER", "https://idp.example")
    monkeypatch.setenv("COD_DOC_OIDC_CLIENT_ID", "cid")
    monkeypatch.setenv("COD_DOC_OIDC_CLIENT_SECRET", "sec")
    monkeypatch.setenv(
        "COD_DOC_OIDC_REDIRECT_URI", "https://cod-doc.example.dev/auth/oidc/callback"
    )


@pytest.fixture
def idp(monkeypatch: pytest.MonkeyPatch) -> None:
    """Провайдер на границе oidc_service: discovery/обмен/userinfo."""

    def fake_exchange(cfg: Config, discovery: dict[str, Any], *, code: str, verifier: str) -> str:
        if code != "good-code":
            msg = "bad code"
            raise oidc_service.OidcError(msg)
        return "access-token"

    monkeypatch.setattr(oidc_service, "discover", lambda cfg: dict(_IDP_DISCOVERY))
    monkeypatch.setattr(oidc_service, "exchange_code", fake_exchange)
    monkeypatch.setattr(
        oidc_service, "fetch_userinfo", lambda d, at: {"sub": LINKED_SUB, "preferred_username": "a"}
    )


@pytest.fixture
def linked(store: None, monkeypatch: pytest.MonkeyPatch) -> None:
    # Реестр из одного проекта p1, где alice admin — она оператор узла и видит
    # «/». Авторизацию по проектам проверяет tests/api/test_web_access.py.
    monkeypatch.setattr(acc, "registry_project_uids", lambda: {"demo": "p1"})
    factory = acc.open_store()
    assert factory is not None
    with transactional(factory) as s:
        acc.add_member(s, handle="alice", project_uid="p1", role="admin", author=ADMIN)
        acc.oidc_link(s, handle="alice", sub=LINKED_SUB, author=ADMIN)


@pytest.fixture
def web_client() -> Iterator[TestClient]:
    from cod_doc.api.server import app

    # Хост — тот же, что в redirect URI: на другом вход сначала уводит туда (WRK-006).
    with TestClient(app, base_url=BASE, follow_redirects=False) as client:
        client.headers["origin"] = BASE  # как браузер со своей страницы (DEBT-112)
        yield client


def _denials() -> list[dict[str, Any]]:
    factory = acc.open_store()
    assert factory is not None
    with factory() as s:
        rows = s.scalars(
            select(ActivityEventModel).where(ActivityEventModel.kind == "auth.denied")
        ).all()
        return [r.payload for r in rows]


def _login(client: TestClient) -> None:
    """login → callback: полный флоу, куки живут в client."""
    r = client.get("/auth/oidc/login", params={"next": "/p/demo"})
    assert r.status_code == 303, r.text
    assert r.headers["location"].startswith("https://idp.example/authorize?")
    state = client.cookies[oidc_service.STATE_COOKIE]
    r = client.get("/auth/oidc/callback", params={"code": "good-code", "state": state})
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/p/demo"


# --- фича выключена: как раньше -------------------------------------------------


def test_gate_off_web_open_api_bearer_only(store: None, web_client: TestClient) -> None:
    """Issuer пуст — гейт пропускает веб; /api/v1 остаётся за Bearer."""
    assert web_client.get("/").status_code == 200
    assert web_client.get("/api/v1/projects").status_code == 401


# --- фича включена ---------------------------------------------------------------


def test_gate_redirects_web_and_leaves_auth_static_api(
    store: None, oidc_env: None, idp: None, web_client: TestClient
) -> None:
    r = web_client.get("/")
    assert r.status_code == 303
    assert r.headers["location"] == "/auth/oidc/login?next=%2F"
    # маршруты логина открыты, статика — тоже
    login = web_client.get("/auth/oidc/login")
    assert login.status_code == 303  # → провайдер
    assert web_client.get("/static/favicon.svg").status_code == 200
    # /api/v1 остаётся за Bearer-гейтом; legacy API — как раньше
    assert web_client.get("/api/v1/projects").status_code == 401
    assert web_client.get("/api/health").status_code == 200


def test_gate_503_when_oidc_on_but_store_missing(oidc_env: None, web_client: TestClient) -> None:
    r = web_client.get("/")
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "SYNC-205"


def test_full_login_flow_page_and_header(
    store: None, linked: None, oidc_env: None, idp: None, web_client: TestClient
) -> None:
    _login(web_client)
    assert oidc_service.SESSION_COOKIE in web_client.cookies
    page = web_client.get("/")
    assert page.status_code == 200
    assert "alice" in page.text  # хендл в шапке (scope["state"]["web_handle"])
    assert "/auth/logout" in page.text
    # вход без сессии на страницу проекта ведёт обратно на логин с next
    other = TestClient(web_client.app, follow_redirects=False)  # свежий клиент без кук
    r = other.get("/p/demo", follow_redirects=False)
    assert r.status_code == 303
    assert "next=%2Fp%2Fdemo" in r.headers["location"]


def test_logout_clears_session(
    store: None, linked: None, oidc_env: None, idp: None, web_client: TestClient
) -> None:
    _login(web_client)
    r = web_client.get("/auth/logout")
    assert r.status_code == 303
    assert web_client.get("/").status_code == 303  # сессии больше нет


def test_disabled_actor_session_dies_immediately(
    store: None, linked: None, oidc_env: None, idp: None, web_client: TestClient
) -> None:
    """F3 (ревью #282, раунд 4): actor disable закрывает веб-вход сразу, не дожидаясь TTL."""
    _login(web_client)
    assert web_client.get("/").status_code == 200  # сессия жива
    factory = acc.open_store()
    assert factory is not None
    with transactional(factory) as s:
        acc.disable_actor(s, handle="alice", author=ADMIN)
    assert web_client.get("/").status_code == 303  # сессия умерла вместе с актёром


def test_unknown_sub_denied_and_logged(
    store: None, oidc_env: None, idp: None, web_client: TestClient
) -> None:
    # linked-фикстуры нет: sub в userinfo никому не привязан
    web_client.get("/auth/oidc/login", follow_redirects=False)
    state = web_client.cookies[oidc_service.STATE_COOKIE]
    r = web_client.get("/auth/oidc/callback", params={"code": "good-code", "state": state})
    assert r.status_code == 403
    assert "не привязан" in r.text
    assert [d["code"] for d in _denials()] == ["SYNC-201"]
    assert [d["path"] for d in _denials()] == ["/auth/oidc/callback"]


def test_state_mismatch_denied(
    store: None, linked: None, oidc_env: None, idp: None, web_client: TestClient
) -> None:
    web_client.get("/auth/oidc/login", follow_redirects=False)
    r = web_client.get("/auth/oidc/callback", params={"code": "good-code", "state": "forged"})
    assert r.status_code == 403
    assert "state" in r.text
    assert [d["code"] for d in _denials()] == ["SYNC-201"]


def test_idp_error_param_denied(
    store: None, linked: None, oidc_env: None, idp: None, web_client: TestClient
) -> None:
    """Отмена входа у провайдера — страница ошибки, но не «перебор»:
    лимитер и журнал auth.denied не трогаем (ревью #282, раунд 5)."""
    web_client.get("/auth/oidc/login", follow_redirects=False)
    state = web_client.cookies[oidc_service.STATE_COOKIE]
    r = web_client.get("/auth/oidc/callback", params={"error": "access_denied", "state": state})
    assert r.status_code == 403
    assert "access_denied" in r.text
    assert _denials() == []  # отмена — не атака
    # и лимитер цел: следующая попытка логина не встречает 429
    assert web_client.get("/auth/oidc/login", follow_redirects=False).status_code == 303


def test_login_attempts_rate_limited(
    store: None, oidc_env: None, idp: None, web_client: TestClient
) -> None:
    from cod_doc.api.auth import FAILURES_PER_WINDOW

    web_client.get("/auth/oidc/login", follow_redirects=False)
    codes = []
    for _ in range(FAILURES_PER_WINDOW + 1):
        r = web_client.get("/auth/oidc/callback", params={"code": "good-code", "state": "forged"})
        codes.append(r.status_code)
    assert codes[:FAILURES_PER_WINDOW] == [403] * FAILURES_PER_WINDOW
    assert codes[-1] == 429
    blocked = web_client.get("/auth/oidc/callback", params={"code": "good-code", "state": "forged"})
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) > 0


def test_gate_next_preserves_query(
    store: None, linked: None, oidc_env: None, idp: None, web_client: TestClient
) -> None:
    """``&`` внутри query не режет ``next``: значение — urlencode-параметр."""
    r = web_client.get("/p/demo?tag=a&b=2", follow_redirects=False)
    assert r.status_code == 303
    location = r.headers["location"]
    assert location == "/auth/oidc/login?next=%2Fp%2Fdemo%3Ftag%3Da%26b%3D2"
    # полный вход возвращает ровно на исходный адрес с query
    r = web_client.get(location, follow_redirects=False)
    assert r.status_code == 303  # → провайдер
    state = web_client.cookies[oidc_service.STATE_COOKIE]
    r = web_client.get("/auth/oidc/callback", params={"code": "good-code", "state": state})
    assert r.status_code == 303, r.text
    assert r.headers["location"] == "/p/demo?tag=a&b=2"


def test_non_ascii_state_cookie_denied_not_500(
    store: None, linked: None, oidc_env: None, idp: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """compare_digest на байтах: кука с не-ASCII — отказ, не TypeError/500.

    httpx2-клиент не пускает не-ASCII в заголовки, поэтому хендлер зовётся
    напрямую с сырым scope: настоящий браузер шлёт байты, приложение
    декодирует их латин-1 — в строке куки не-ASCII.
    """
    from starlette.requests import Request

    from cod_doc.api.web.pages import auth as auth_page
    from cod_doc.config import Config

    monkeypatch.setattr(
        auth_page,
        "get_config",
        lambda: Config(
            oidc_issuer="https://idp.example",
            oidc_client_id="cid",
            oidc_client_secret="sec",
            oidc_redirect_uri="https://cod-doc.example.dev/auth/oidc/callback",
        ),
    )
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/auth/oidc/callback",
        "query_string": b"code=good-code&state=x",
        "headers": [(b"cookie", f"{oidc_service.STATE_COOKIE}=ññ".encode("latin-1"))],
        "client": ("1.2.3.4", 1),
    }
    response = auth_page.oidc_callback(Request(scope), code="good-code", state="x")
    assert response.status_code == 403
    assert [d["code"] for d in _denials()] == ["SYNC-201"]


async def test_websocket_without_session_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from cod_doc.api.web_session import SessionGate

    # фича включена: без env гейт пропустил бы websocket как до 0056
    monkeypatch.setenv("COD_DOC_OIDC_ISSUER", "https://idp.example")
    monkeypatch.setenv("COD_DOC_OIDC_CLIENT_ID", "cid")
    monkeypatch.setenv("COD_DOC_OIDC_CLIENT_SECRET", "sec")

    async def app(scope: Any, receive: Any, send: Any) -> None:
        pytest.fail("гейт пропустил websocket без сессии")

    sent: list[MutableMapping[str, Any]] = []

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    acc.init_store()
    try:
        gate = SessionGate(app, protected=lambda _p: True)
        scope = {
            "type": "websocket",
            "path": "/ws/projects/x",
            "headers": [],
            "client": ("1.2.3.4", 1),
        }
        await gate(scope, receive, send)
    finally:
        acc._ENGINES.clear()
    assert sent == [{"type": "websocket.close", "code": 1008}]


def test_web_session_path_classification() -> None:
    from cod_doc.api.web_session import is_web_session_path

    assert is_web_session_path("/")
    assert is_web_session_path("/p/demo")
    assert is_web_session_path("/settings")
    assert is_web_session_path("/ws/projects/x")
    assert not is_web_session_path("/api/v1/x")
    assert not is_web_session_path("/api/health")
    assert not is_web_session_path("/auth/oidc/login")
    assert not is_web_session_path("/static/js/app.js")
    # границы сегментов (ревью #282): похожий префикс — обычная веб-страница
    assert is_web_session_path("/apiary")
    assert is_web_session_path("/staticfoo")
    assert is_web_session_path("/authentication")


# --- второй домен и прокси (WRK-006, WRK-007) ------------------------------------


def _client(base_url: str, peer: str = "testclient") -> TestClient:
    from cod_doc.api import deps
    from cod_doc.api.server import app
    from cod_doc.config import Config

    deps.set_config(Config.load())
    return TestClient(app, base_url=base_url, client=(peer, 5000), follow_redirects=False)


def test_login_from_another_host_moves_to_the_callback_host(
    store: None, oidc_env: None, idp: None
) -> None:
    other = _client("https://old.example.net")
    r = other.get("/auth/oidc/login", params={"next": "/p/demo/docs?q=a&b=1"})
    assert r.status_code == 303
    assert not other.cookies
    target = r.headers["location"]
    assert target.startswith("https://cod-doc.example.dev/auth/oidc/login?")

    canonical = _client("https://cod-doc.example.dev")
    r = canonical.get(target)
    assert r.headers["location"].startswith("https://idp.example/authorize?")
    assert canonical.cookies[oidc_service.NEXT_COOKIE].strip('"') == "/p/demo/docs?q=a&b=1"


def test_login_redirect_neither_loops_nor_leaves_the_site(
    store: None, oidc_env: None, idp: None
) -> None:
    other = _client("https://old.example.net")
    r = other.get("/auth/oidc/login", params={"next": "https://evil.example/x"})
    assert "next=%2F&" in r.headers["location"]
    # Прокси подменил Host: второй раз на тот же адрес не уводим.
    r = other.get("/auth/oidc/login", params={"canonical": "1"})
    assert r.headers["location"].startswith("https://idp.example/authorize?")


@pytest.mark.parametrize(
    ("peer", "proto", "secure"),
    [
        ("10.9.0.2", "https", True),
        ("10.9.0.2", "http", False),
        ("203.0.113.7", "https", False),
    ],
)
def test_cookies_are_secure_only_behind_a_trusted_https_proxy(
    linked: None,
    oidc_env: None,
    idp: None,
    monkeypatch: pytest.MonkeyPatch,
    peer: str,
    proto: str,
    secure: bool,
) -> None:
    monkeypatch.setenv("COD_DOC_TRUSTED_PROXIES", "10.9.0.0/16")
    client = _client("http://cod-doc.example.dev", peer)
    headers = {"x-forwarded-proto": proto}
    r = client.get("/auth/oidc/login", headers=headers)
    cookies = r.headers.get_list("set-cookie")
    assert len(cookies) == 3
    assert all(("Secure" in c) is secure for c in cookies)

    pairs = dict(c.split(";")[0].split("=", 1) for c in cookies)
    client.cookies.clear()
    r = client.get(
        "/auth/oidc/callback",
        params={"code": "good-code", "state": pairs[oidc_service.STATE_COOKIE]},
        headers={**headers, "cookie": "; ".join(f"{k}={v}" for k, v in pairs.items())},
    )
    session = next(
        c for c in r.headers.get_list("set-cookie") if c.startswith(oidc_service.SESSION_COOKIE)
    )
    assert ("Secure" in session) is secure


# --- ASI-046: личность сессии для маршрутов ассистента ---------------------------


def _member_in_demo(monkeypatch: pytest.MonkeyPatch, role: str) -> None:
    """alice — ``role`` в проекте demo (uid p1); реестр и uid — без БД проекта."""
    monkeypatch.setattr(acc, "registry_project_uids", lambda: {"demo": "p1"})
    monkeypatch.setattr(acc, "project_uid_for_slug", lambda slug: "p1" if slug == "demo" else None)
    factory = acc.open_store()
    assert factory is not None
    with transactional(factory) as s:
        acc.add_member(s, handle="alice", project_uid="p1", role=role, author=ADMIN)
        acc.oidc_link(s, handle="alice", sub=LINKED_SUB, author=ADMIN)


def _behind_gate(app: FastAPI) -> TestClient:
    """``app`` под SessionGate с живой кукой alice."""
    from cod_doc.api.web_session import SessionGate

    factory = acc.open_store()
    assert factory is not None
    identity = oidc_service.login_with_store(factory, sub=LINKED_SUB, ip="1.2.3.4")
    assert identity is not None
    cookie = oidc_service.issue_session_value(
        oidc_service.session_key(factory), actor_uid=identity.actor_uid, handle=identity.handle
    )
    client = TestClient(SessionGate(app, protected=lambda _p: True), base_url=BASE)
    client.cookies.set(oidc_service.SESSION_COOKIE, cookie)
    return client


@pytest.mark.parametrize(
    ("headers", "allowed"),
    [
        ({"origin": BASE}, True),
        ({"origin": BASE + ":443"}, True),
        ({"origin": "https://pages.example.dev"}, False),
        ({"origin": "http://cod-doc.example.dev"}, False),
        ({"origin": BASE + ":8443"}, False),
        ({"origin": "null", "referer": BASE + "/p/demo"}, False),
        ({"origin": "https://[broken"}, False),
        # Без Origin решает Referer; нет обоих — отказ.
        ({"referer": BASE + "/p/demo/tasks"}, True),
        ({"referer": "https://pages.example.dev/"}, False),
        ({}, False),
    ],
)
def test_session_write_only_from_own_page(
    store: None,
    oidc_env: None,
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
    allowed: bool,
) -> None:
    """DEBT-112: кука ходит и с соседнего поддомена, запись и websocket оттуда — отказ."""
    _member_in_demo(monkeypatch, "writer")
    echo = FastAPI()
    writes: list[str] = []

    @echo.api_route("/p/demo/echo", methods=["GET", "POST", "PATCH", "DELETE"])
    def _echo(request: Request) -> dict[str, str]:
        writes.append(request.method)
        return {}

    @echo.websocket("/ws/projects/demo")
    async def _feed(ws: WebSocket) -> None:
        await ws.accept()
        await ws.send_text("ok")
        await ws.close()

    client = _behind_gate(echo)
    for method in ("POST", "PATCH", "DELETE"):
        r = client.request(method, "/p/demo/echo", headers=headers)
        assert r.status_code == (200 if allowed else 403), method
    assert writes == (["POST", "PATCH", "DELETE"] if allowed else [])
    denied = [d for d in _denials() if d["code"] == "SYNC-202"]
    assert len(denied) == (0 if allowed else 3)
    # Чтение по ссылке с чужого сайта остаётся.
    assert client.get("/p/demo/echo", headers=headers).status_code == 200

    ws_url = "wss://cod-doc.example.dev/ws/projects/demo"
    if allowed:
        with client.websocket_connect(ws_url, headers=headers) as ws:
            assert ws.receive_text() == "ok"
    else:
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect(ws_url, headers=headers) as ws,
        ):
            ws.receive_text()


def test_gate_exposes_identity_to_routes(
    store: None, oidc_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    _member_in_demo(monkeypatch, "responder")
    seen: dict[str, Any] = {}
    echo = FastAPI()

    @echo.get("/p/demo/echo")
    def _echo(request: Request) -> dict[str, str]:
        identity = request.state.web_identity
        seen.update(handle=identity.handle, role=identity.roles.get("p1"))
        return {}

    client = _behind_gate(echo)
    assert client.get("/p/demo/echo").status_code == 200
    assert seen == {"handle": "alice", "role": "responder"}


def test_reader_gets_403_on_assist_close(
    store: None, oidc_env: None, idp: None, monkeypatch: pytest.MonkeyPatch, web_client: TestClient
) -> None:
    _member_in_demo(monkeypatch, "reader")
    _login(web_client)
    assert web_client.post("/p/demo/assist/AS-001/close").status_code == 403
    # ход reader'у гейт пропускает: дальше решает маршрут и сервис под привязкой
    assert web_client.post("/p/demo/assist/turn").status_code != 403
