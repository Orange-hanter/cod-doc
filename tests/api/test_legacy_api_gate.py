"""DEBT-108: legacy ``/api/*`` не отвечает без токена или веб-сессии."""

from __future__ import annotations

import re
from types import MappingProxyType
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from cod_doc.api import auth, web_access
from cod_doc.api.legacy_gate import OPEN_PATHS, is_legacy_api_path
from cod_doc.api.server import app
from cod_doc.cli.cmd_audit import _iter_route_entries
from cod_doc.config import Config, ProjectEntry
from cod_doc.services import access_service as acc
from cod_doc.services import oidc_service
from cod_doc.services.request_identity import Identity

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

ADMIN = "human:root"
UIDS = {"demo": "u-demo", "other": "u-other"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    """Два проекта в реестре, хранилища доступа ещё нет."""
    cfg = Config(api_key="sk", model="t/m", base_url="https://x")
    for name in UIDS:
        (tmp_path / name).mkdir()
        cfg.add_project(ProjectEntry(name=name, path=str(tmp_path / name)))
    monkeypatch.setattr(acc, "project_uid_for_slug", UIDS.get)
    monkeypatch.setattr(acc, "registry_project_uids", lambda: dict(UIDS))
    # Лимитеры живут на модульном app: отказы этих тестов не должны копиться для чужих.
    monkeypatch.setattr(auth.RateLimiter, "hit", lambda *_a, **_kw: 0)
    with TestClient(app, base_url="https://cod-doc.example.dev", follow_redirects=False) as c:
        yield c
    acc._ENGINES.clear()


@pytest.fixture
def store(client: TestClient) -> None:
    acc.init_store()


def _enable_oidc() -> None:
    """В файл, а не в окружение: сохранённый конфиг важнее переменных."""
    cfg = Config.load()
    cfg.oidc_issuer = "https://idp.example"
    cfg.oidc_client_id = "cid"
    cfg.oidc_client_secret = "sec"
    cfg.save()


def _member(handle: str, **roles: str) -> dict[str, str]:
    """Участник с ролями по слагам → заголовок с его токеном."""
    with acc.store_session() as s:
        for slug, role in roles.items():
            acc.add_member(s, handle=handle, project_uid=UIDS[slug], role=role, author=ADMIN)
        token = acc.create_token(s, handle=handle, label="t", author=ADMIN).token
    return {"Authorization": f"Bearer {token}"}


def _api_routes() -> list[tuple[str, str]]:
    found = {
        (method, re.sub(r"\{[^}]+\}", "demo", path))
        for path, methods in _iter_route_entries(app.routes)
        if path.startswith("/api/")
        for method in methods
    }
    return sorted(found)


def test_every_api_route_is_closed_without_credentials(client: TestClient, store: None) -> None:
    routes = _api_routes()
    assert ("DELETE", "/api/projects/demo") in routes
    assert ("GET", "/api/projects/demo/structure/latest") in routes
    answers = {
        (method, path): client.request(method, path).status_code
        for method, path in routes
        if path not in OPEN_PATHS
    }
    assert {route: code for route, code in answers.items() if code != 401} == {}


def test_open_paths_stay_open(client: TestClient, store: None) -> None:
    assert client.get("/api/health").status_code == 200
    # Дошёл до маршрута: репозиторий не зарегистрирован, а не «нужен токен».
    assert client.post("/api/webhook/github", json={}).status_code == 404


def test_without_store_nothing_changes(client: TestClient) -> None:
    assert client.get("/api/projects").status_code == 200


@pytest.mark.parametrize("reason", ["require_auth", "oidc"])
def test_node_without_store_is_closed(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    if reason == "oidc":
        _enable_oidc()
    else:
        monkeypatch.setenv("COD_DOC_REQUIRE_AUTH", "1")
    assert client.get("/api/projects").status_code == 503


def test_token_opens_own_project_only(client: TestClient, store: None) -> None:
    alice = _member("alice", demo="admin")
    assert client.get("/api/projects/demo", headers=alice).status_code == 200
    for path in ("/api/projects/other", "/api/projects", "/api/config", "/api/webhooks"):
        r = client.get(path, headers=alice)
        assert (r.status_code, r.json()["error"]["code"]) == (403, "SYNC-202"), path


def test_operator_token_opens_node_routes(client: TestClient, store: None) -> None:
    root = _member("root", demo="admin", other="admin")
    for path in ("/api/projects", "/api/config", "/api/webhooks", "/api/daemon/status"):
        assert client.get(path, headers=root).status_code == 200, path


def test_web_session_opens_api(client: TestClient, store: None) -> None:
    _enable_oidc()
    _member("root", demo="admin", other="admin")
    factory = acc.open_store()
    assert factory is not None
    with acc.store_session() as s:
        acc.oidc_link(s, handle="root", sub="sub-1", author=ADMIN)
    identity = oidc_service.login_with_store(factory, sub="sub-1", ip="")
    assert identity is not None
    cookie = oidc_service.issue_session_value(
        oidc_service.session_key(factory), actor_uid=identity.actor_uid, handle="root"
    )
    client.cookies.set(oidc_service.SESSION_COOKIE, cookie)
    assert client.get("/api/projects").status_code == 200
    # Ни Origin, ни Referer — не браузер: ему нужен токен, а не кука (DEBT-112).
    assert client.post("/api/daemon/stop").status_code == 403
    own = {"Origin": "https://cod-doc.example.dev"}
    assert client.post("/api/daemon/stop", headers=own).status_code == 200
    foreign = {"Origin": "https://pages.example.dev"}
    assert client.post("/api/daemon/stop", headers=foreign).status_code == 403
    # Неверный токен не подменяется живой сессией.
    bad = client.get("/api/projects", headers={"Authorization": "Bearer cdt_x"})
    assert bad.status_code == 401
    client.cookies.set(oidc_service.SESSION_COOKIE, cookie + "x")
    assert client.get("/api/projects").status_code == 401


@pytest.mark.parametrize(
    ("role", "method", "path", "allowed"),
    [
        ("reader", "GET", "/api/projects/demo/tasks", True),
        ("reader", "POST", "/api/projects/demo/tasks", False),
        ("responder", "PATCH", "/api/projects/demo/tasks/T-1", False),
        ("writer", "PATCH", "/api/projects/demo/tasks/T-1", True),
        ("writer", "POST", "/api/projects/demo/run", True),
        ("admin", "DELETE", "/api/projects/demo", False),
        ("admin", "DELETE", "/api/projects/demo/", False),
        ("admin", "POST", "/api/projects", False),
        ("admin", "POST", "/api/daemon/stop", False),
    ],
)
def test_roles(role: str, method: str, path: str, *, allowed: bool) -> None:
    """Одна роль в одном из двух проектов — не оператор узла."""
    identity = Identity(
        actor_uid="a",
        handle="alice",
        kind="human",
        token_label="t",
        authors=MappingProxyType({}),
        roles=MappingProxyType({"u-demo": role}),
    )
    verdict = web_access.decide(
        identity,
        method=method,
        path=path,
        websocket=False,
        uid_of=UIDS.get,
        registry=lambda: UIDS,
    )
    assert isinstance(verdict, web_access.Allow) is allowed


def test_agent_websocket_is_closed(client: TestClient, store: None) -> None:
    """Запуск агента по websocket: без токена и под reader'ом — отказ до accept."""
    url = "/api/ws/projects/demo/run"
    for headers in ({}, _member("alice", demo="reader"), _member("bob", other="admin")):
        with (
            pytest.raises(WebSocketDisconnect),
            client.websocket_connect(url, headers=headers) as ws,
        ):
            ws.receive_json()


def test_path_classification() -> None:
    for path in ("/api", "/api/projects", "/api/docs", "/api/v1x", "/api/health/x", "/api//v1"):
        assert is_legacy_api_path(path), path
    for path in ("/api/v1/projects", "/api/sync/v1", "/api/health", "/apiary", "/p/api"):
        assert not is_legacy_api_path(path), path
