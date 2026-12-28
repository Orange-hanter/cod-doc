"""Вход приложения-читалки: согласие → код → токен чтения → отзыв (``/auth/app``)."""

from __future__ import annotations

import base64
import hashlib
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from cod_doc.api.web.pages import auth_app
from cod_doc.infra.db import transactional
from cod_doc.services import access_service as acc
from cod_doc.services import oidc_service
from cod_doc.services.request_identity import ROLE_READER

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cod_doc.services.request_identity import Identity

ADMIN = "human:root"
SUB = "sub-alice-1"
BASE = "https://cod-doc.example.dev"
STATE = "s" * 32
VERIFIER = "v" * 64
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip("=")
)
ASK = {"challenge": CHALLENGE, "state": STATE}


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    from cod_doc.api.web.pages import auth as auth_page
    from cod_doc.api.web_session import _GATE_CACHE

    # Гейт кэширует «OIDC включён» на процесс: без сброса следующий модуль получит вход.
    _GATE_CACHE.clear()
    limiters = (auth_app._FAILS, auth_page._FAILS)
    for limiter in limiters:
        limiter._hits.clear()
    yield
    _GATE_CACHE.clear()
    for limiter in limiters:
        limiter._hits.clear()
    acc._ENGINES.clear()


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """Сервер с OIDC; alice — admin в p1 и не участник p2."""
    from cod_doc.api.server import app

    monkeypatch.setenv("COD_DOC_OIDC_ISSUER", "https://idp.example")
    monkeypatch.setenv("COD_DOC_OIDC_CLIENT_ID", "cid")
    monkeypatch.setenv("COD_DOC_OIDC_CLIENT_SECRET", "sec")
    monkeypatch.setenv("COD_DOC_OIDC_REDIRECT_URI", f"{BASE}/auth/oidc/callback")
    monkeypatch.setattr(
        oidc_service, "discover", lambda _: {"authorization_endpoint": "https://idp.example/a"}
    )
    monkeypatch.setattr(oidc_service, "exchange_code", lambda *_, **__: "at")
    monkeypatch.setattr(oidc_service, "fetch_userinfo", lambda *_: {"sub": SUB})
    monkeypatch.setattr(acc, "registry_project_uids", lambda: {"demo": "p1", "secret": "p2"})
    acc.init_store()
    with acc.store_session() as s:
        acc.add_member(s, handle="alice", project_uid="p1", role="admin", author=ADMIN)
        acc.oidc_link(s, handle="alice", sub=SUB, author=ADMIN)
    with TestClient(app, base_url=BASE, follow_redirects=False) as c:
        yield c


def _login(client: TestClient) -> None:
    """Вход с ``/auth/app``: провайдер возвращает на ту же страницу согласия."""
    r = client.get("/auth/app", params=ASK)
    assert r.status_code == 303
    r = client.get(r.headers["location"])
    state = client.cookies[oidc_service.STATE_COOKIE]
    r = client.get("/auth/oidc/callback", params={"code": "c", "state": state})
    back = urlsplit(r.headers["location"])
    assert back.path == "/auth/app"
    assert parse_qs(back.query) == {k: [v] for k, v in ASK.items()}
    page = client.get(r.headers["location"])
    assert page.status_code == 200
    assert "alice" in page.text


def _code(client: TestClient) -> str:
    r = client.post("/auth/app", data=ASK, headers={"origin": BASE})
    assert r.status_code == 303, r.text
    target = urlsplit(r.headers["location"])
    assert (target.scheme, target.netloc) == ("coddocviewer", "auth")
    query = parse_qs(target.query)
    assert query["state"] == [STATE]
    return query["code"][0]


def _token(client: TestClient) -> str:
    _login(client)
    r = client.post("/auth/app/token", json={"code": _code(client), "verifier": VERIFIER})
    assert r.status_code == 200, r.text
    token: str = r.json()["token"]
    return token


def _identity(token: str) -> Identity | None:
    factory = acc.open_store()
    assert factory is not None
    with transactional(factory) as s:
        return acc.authenticate(s, token)


def _bearer(token: str) -> dict[str, Any]:
    return {"Authorization": f"Bearer {token}"}


def test_login_gives_admin_a_read_only_token(client: TestClient) -> None:
    token = _token(client)
    assert token.startswith(acc.READ_TOKEN_PREFIX)
    identity = _identity(token)
    assert identity is not None
    assert dict(identity.roles) == {"p1": ROLE_READER}
    assert not identity.authors
    r = client.get("/api/v1/projects", headers=_bearer(token))
    assert r.json() == {"projects": ["demo"]}


def test_read_token_cannot_become_a_full_one(client: TestClient) -> None:
    token = _token(client)
    assert _identity(acc.TOKEN_PREFIX + token.removeprefix(acc.READ_TOKEN_PREFIX)) is None
    r = client.post("/api/sync/v1/projects/p1/tokens", json={"label": "x"}, headers=_bearer(token))
    assert r.status_code == 403


def test_revoke_closes_the_token(client: TestClient) -> None:
    token = _token(client)
    assert client.post("/auth/app/revoke", headers=_bearer(token)).status_code == 204
    assert _identity(token) is None
    assert client.post("/auth/app/revoke", headers=_bearer("cdr_x")).status_code == 204


def test_revoke_leaves_full_tokens_alone(client: TestClient) -> None:
    with acc.store_session() as s:
        full = acc.create_token(s, handle="alice", label="mac", author=ADMIN).token
    client.post("/auth/app/revoke", headers=_bearer(full))
    assert _identity(full) is not None


def test_unlink_closes_the_token(client: TestClient) -> None:
    token = _token(client)
    with acc.store_session() as s:
        acc.oidc_unlink(s, handle="alice", author=ADMIN)
    assert _identity(token) is None
    with acc.store_session() as s:
        acc.oidc_link(s, handle="alice", sub="sub-new", author=ADMIN)
    assert _identity(token) is None


def test_relink_to_another_sub_closes_the_token(client: TestClient) -> None:
    token = _token(client)
    with acc.store_session() as s:
        acc.oidc_link(s, handle="alice", sub="sub-new", author=ADMIN)
    assert _identity(token) is None


def test_token_expires(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    token = _token(client)
    monkeypatch.setattr(acc, "READ_TOKEN_TTL", timedelta(0))
    assert _identity(token) is None


def test_code_needs_its_verifier_and_is_not_a_session(client: TestClient) -> None:
    _login(client)
    code = _code(client)
    r = client.post("/auth/app/token", json={"code": code, "verifier": "w" * 64})
    assert r.status_code == 403
    session = client.cookies[oidc_service.SESSION_COOKIE]
    r = client.post("/auth/app/token", json={"code": session, "verifier": VERIFIER})
    assert r.status_code == 403
    client.cookies.clear()
    client.cookies.set(oidc_service.SESSION_COOKIE, code)
    assert client.get("/p/demo").headers["location"].startswith("/auth/oidc/login")


def test_expired_code_is_refused(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _login(client)
    monkeypatch.setattr(oidc_service, "APP_CODE_TTL", -1)
    r = client.post("/auth/app/token", json={"code": _code(client), "verifier": VERIFIER})
    assert r.status_code == 403


def test_actor_disabled_before_exchange_gets_nothing(client: TestClient) -> None:
    _login(client)
    code = _code(client)
    with acc.store_session() as s:
        acc.disable_actor(s, handle="alice", author=ADMIN)
    r = client.post("/auth/app/token", json={"code": code, "verifier": VERIFIER})
    assert r.status_code == 403


@pytest.mark.parametrize("origin", ["https://artifacts.example.dev", "null", ""])
def test_consent_only_from_own_page(client: TestClient, origin: str) -> None:
    _login(client)
    r = client.post("/auth/app", data=ASK, headers={"origin": origin})
    assert r.status_code == 403


def test_consent_page_is_not_framable_and_checks_input(client: TestClient) -> None:
    _login(client)
    page = client.get("/auth/app", params=ASK)
    assert page.headers["content-security-policy"] == "frame-ancestors 'none'"
    bad = client.get("/auth/app", params={"challenge": "short", "state": STATE})
    assert bad.status_code == 403


def test_token_endpoint_limits_guessing(client: TestClient) -> None:
    body = {"code": "x.y", "verifier": VERIFIER}
    codes = [client.post("/auth/app/token", json=body).status_code for _ in range(11)]
    assert codes == [403] * 10 + [429]
