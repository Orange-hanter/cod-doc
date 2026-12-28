"""DEBT-108: legacy ``/api/*`` под гейтом — Bearer или кукисессия, доступ по роли.

До правки эти маршруты не закрывал ни один гейт: узел отдавал наружу реестр
проектов и задачи и принимал запись без входа.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from cod_doc.api.legacy_gate import _OPEN_PATHS
from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import Project as ProjectEntity
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import access_service as acc
from cod_doc.services import oidc_service

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

ADMIN = "human:root"
HOST = "cod-doc.example.dev"
SAME_SITE = {"origin": f"https://{HOST}"}


def _register(tmp_path: Path, migrate_db: Callable[[Path], None], slug: str) -> tuple[str, Path]:
    repo = tmp_path / f"{slug}-repo"
    (repo / ".cod-doc").mkdir(parents=True)
    db_path = repo / ".cod-doc" / "state.db"
    migrate_db(db_path)
    entry = ProjectEntry(name=slug, path=str(repo))
    Config.load().add_project(entry)
    Project(entry).init()
    engine = make_engine(f"sqlite:///{db_path}")
    with transactional(make_session_factory(engine)) as session:
        ProjectRepository(session).add(
            ProjectEntity(slug=slug, title=slug, root_path=str(repo), config={})
        )
    engine.dispose()
    return acc.project_uid_for(entry), db_path


@pytest.fixture
def projects(tmp_path: Path, migrate_db: Callable[[Path], None]) -> dict[str, tuple[str, Path]]:
    return {s: _register(tmp_path, migrate_db, s) for s in ("demo", "other")}


@pytest.fixture
def store() -> Iterator[None]:
    acc.init_store()
    yield
    acc._ENGINES.clear()


@pytest.fixture
def oidc_on() -> None:
    cfg = Config.load()
    cfg.oidc_issuer = "https://idp.example"
    cfg.oidc_client_id = "cid"
    cfg.oidc_client_secret = "sec"
    cfg.save()


@pytest.fixture
def client() -> Iterator[TestClient]:
    from cod_doc.api.server import app

    # Лимитер отказов живёт в экземпляре middleware: без пересборки стека 401 одного
    # теста дошли бы до 429 в следующем.
    app.middleware_stack = None
    with TestClient(app, base_url=f"https://{HOST}", follow_redirects=False) as c:
        yield c
    app.middleware_stack = None


def _member(roles: dict[str, str]) -> str:
    """Участник ``alice`` с ролями по проектам; вернуть её ``actor_uid``."""
    factory = acc.open_store()
    assert factory is not None
    with transactional(factory) as s:
        for uid, role in roles.items():
            acc.add_member(s, handle="alice", project_uid=uid, role=role, author=ADMIN)
        acc.oidc_link(s, handle="alice", sub="sub-alice", author=ADMIN)
        return acc._actor(s, "alice").uid


def _token(roles: dict[str, str]) -> dict[str, str]:
    _member(roles)
    factory = acc.open_store()
    assert factory is not None
    with transactional(factory) as s:
        token = acc.create_token(s, handle="alice", label="laptop", author=ADMIN).token
    return {"authorization": f"Bearer {token}"}


def _sign_in(client: TestClient, actor_uid: str) -> None:
    factory = acc.open_store()
    assert factory is not None
    value = oidc_service.issue_session_value(
        oidc_service.session_key(factory), actor_uid=actor_uid, handle="alice"
    )
    client.cookies.set(oidc_service.SESSION_COOKIE, value)


def _denied_codes() -> list[str]:
    factory = acc.open_store()
    assert factory is not None
    with factory() as s:
        rows = s.scalars(
            select(ActivityEventModel).where(ActivityEventModel.kind == "auth.denied")
        ).all()
        return [str(r.payload["code"]) for r in rows]


def _api_routes() -> list[tuple[str, str]]:
    """(метод или ``WS``, путь с подставленным ``demo``) каждого маршрута ``/api*``."""
    from cod_doc.api.server import app

    found: list[tuple[str, str]] = []

    def walk(routes: object) -> None:
        for route in routes if isinstance(routes, list | tuple) else []:
            included = getattr(route, "original_router", None)
            if included is not None:
                assert not getattr(route.include_context, "prefix", ""), "префикс не учтён"
                walk(included.routes)
                continue
            path = re.sub(r"\{[^}]+\}", "demo", str(getattr(route, "path", "")))
            if path == "/api" or path.startswith("/api/"):
                found.extend((m, path) for m in sorted(getattr(route, "methods", None) or {"WS"}))

    walk(app.routes)
    return found


def test_every_api_route_is_closed_without_credentials(
    projects: dict[str, tuple[str, Path]], store: None, client: TestClient
) -> None:
    routes = _api_routes()
    # обход жив: в нём и JSON, и websocket, и соседний гейт
    assert {
        ("GET", "/api/projects"),
        ("WS", "/api/ws/projects/demo/run"),
        ("GET", "/api/v1/projects/demo/search"),
    } <= set(routes)
    opened = []
    for method, path in routes:
        if path in _OPEN_PATHS:
            continue
        if method == "WS":
            with pytest.raises(WebSocketDisconnect) as closed, client.websocket_connect(path):
                pass
            if closed.value.code != 1008:
                opened.append((method, path, closed.value.code))
            continue
        # 429 — тот же гейт: перебор маршрутов исчерпывает лимит отказов с адреса
        status = client.request(method, path).status_code
        if status not in (401, 429):
            opened.append((method, path, status))
    assert opened == []


def test_denial_is_bearer_json_and_open_paths_stay_open(
    projects: dict[str, tuple[str, Path]], store: None, client: TestClient
) -> None:
    denied = client.get("/api/projects")
    assert denied.status_code == 401
    assert denied.json()["error"]["code"] == "SYNC-201"
    assert _denied_codes() == ["SYNC-201"]
    assert client.get("/api/health").status_code == 200
    # вебхук доходит до маршрута: репозиторий не зарегистрирован
    assert client.post("/api/webhook/github", json={}).status_code == 404


def test_local_server_without_store_stays_open(
    projects: dict[str, tuple[str, Path]], client: TestClient
) -> None:
    assert client.get("/api/projects").status_code == 200
    assert client.get("/api/projects/demo/tasks").status_code == 200


def test_oidc_without_store_is_closed(
    projects: dict[str, tuple[str, Path]], oidc_on: None, client: TestClient
) -> None:
    denied = client.get("/api/projects")
    assert denied.status_code == 503
    assert denied.json()["error"]["code"] == "SYNC-205"


@pytest.mark.parametrize(
    ("role", "method", "path", "status"),
    [
        ("reader", "GET", "/api/projects/demo/tasks", 200),
        ("reader", "GET", "/api/projects/other/tasks", 403),
        ("reader", "POST", "/api/projects/demo/daemon/stop", 403),
        ("responder", "POST", "/api/projects/demo/run", 403),
        ("writer", "POST", "/api/projects/demo/daemon/stop", 200),
        ("writer", "GET", "/api/projects", 403),
        ("writer", "GET", "/api/config", 403),
        ("writer", "GET", "/api/webhooks", 403),
        ("writer", "POST", "/api/daemon/stop", 403),
        # admin одного проекта — не оператор узла: реестр общий
        ("admin", "DELETE", "/api/projects/demo", 403),
    ],
)
def test_token_access_by_role(
    projects: dict[str, tuple[str, Path]],
    store: None,
    client: TestClient,
    role: str,
    method: str,
    path: str,
    status: int,
) -> None:
    auth = _token({projects["demo"][0]: role})
    resp = client.request(method, path, headers=auth)
    assert resp.status_code == status, resp.text
    if status == 403:
        assert resp.json()["error"]["code"] == "SYNC-202"
        assert _denied_codes() == ["SYNC-202"]


def test_run_socket_is_a_write(
    projects: dict[str, tuple[str, Path]], store: None, client: TestClient
) -> None:
    auth = _token({projects["demo"][0]: "reader"})
    with (
        pytest.raises(WebSocketDisconnect) as closed,
        client.websocket_connect("/api/ws/projects/demo/run", headers=auth),
    ):
        pass
    assert closed.value.code == 1008


def test_operator_reaches_node_routes(
    projects: dict[str, tuple[str, Path]], store: None, client: TestClient
) -> None:
    auth = _token({uid: "admin" for uid, _db in projects.values()})
    for path in ("/api/projects", "/api/config", "/api/daemon/status", "/api/webhooks"):
        assert client.get(path, headers=auth).status_code == 200, path
    assert client.delete("/api/projects/other", headers=auth).status_code == 200


def test_task_write_is_signed_by_token_owner(
    projects: dict[str, tuple[str, Path]], store: None, client: TestClient
) -> None:
    uid, db_path = projects["demo"]
    resp = client.post(
        "/api/projects/demo/tasks", json={"title": "Проверить"}, headers=_token({uid: "writer"})
    )
    assert resp.status_code == 201, resp.text
    engine = make_engine(f"sqlite:///{db_path}")
    try:
        with make_session_factory(engine)() as s:
            row = s.scalars(
                select(ActivityEventModel).where(ActivityEventModel.kind == "task.created")
            ).one()
            assert (str(row.actor_kind), row.actor_id) == ("human", "human:alice")
    finally:
        engine.dispose()


def test_web_session_works_and_foreign_origin_cannot_write(
    projects: dict[str, tuple[str, Path]], store: None, oidc_on: None, client: TestClient
) -> None:
    """Кнопки веба ходят в legacy API с кукой; соседний поддомен с той же кукой — нет."""
    _sign_in(client, _member({uid: "admin" for uid, _db in projects.values()}))
    assert client.get("/api/projects").status_code == 200
    stop = "/api/projects/demo/daemon/stop"
    assert client.post(stop, headers=SAME_SITE).status_code == 200
    for headers in ({}, {"origin": "https://evil.example.dev"}, {"origin": "null"}):
        assert client.post(stop, headers=headers).status_code == 403, headers
    client.cookies.set(oidc_service.SESSION_COOKIE, "forged.value")
    assert client.get("/api/projects").status_code == 401


def test_v1_write_by_reader_is_403_not_500(
    projects: dict[str, tuple[str, Path]], store: None, client: TestClient
) -> None:
    """DEBT-109: отказ сервиса по роли доходит до клиента с причиной."""
    auth = _token({projects["demo"][0]: "reader"})
    export = {
        "version": 1,
        "findings": [
            {"file": "a.py", "line": 1, "category": "bug", "severity": "high", "message": "x"}
        ],
    }
    resp = client.post(
        "/api/v1/projects/demo/findings",
        json={"adapter": "ai_review", "export": export},
        headers=auth,
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == "SYNC-202"
