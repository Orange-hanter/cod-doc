"""ASI-046: маршруты ассистента пишут под личностью OIDC-сессии, без неё — как CLI."""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING, Any

import pytest
from starlette.requests import Request

from cod_doc.api.web._author import web_author
from cod_doc.api.web.assist_identity import identity_scope, web_role
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_engine, make_session_factory
from cod_doc.services import access_service, activity_service, request_identity
from cod_doc.services.request_identity import AccessDeniedError, Identity

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _request(**state: Any) -> Request:
    return Request({"type": "http", "method": "POST", "path": "/", "headers": [], "state": state})


def test_identity_scope_binds_role_and_author(
    tmp_path: Path, migrate_db: Callable[[Path], None], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(access_service, "project_uid_for_slug", lambda slug: f"u-{slug}")
    alice = Identity(
        actor_uid="a1",
        handle="alice",
        kind="human",
        token_label="oidc",
        authors=MappingProxyType({"alice": "human"}),
        roles=MappingProxyType({"u-demo": "writer"}),
    )
    request = _request(web_handle="alice", web_identity=alice)
    db = tmp_path / "state.db"
    migrate_db(db)
    engine = make_engine(f"sqlite:///{db}")
    session = make_session_factory(engine)()
    try:
        with identity_scope(request, "demo"):
            current = request_identity.current()
            assert current is not None
            assert current.handle == "alice"
            assert request_identity.current_role() == "writer"
            activity_service.emit(session, ProjectId(1), "test.event", actor_id=web_author(request))
            with pytest.raises(AccessDeniedError):
                activity_service.emit(session, ProjectId(1), "test.event", actor_id="human:other")
        assert request_identity.current() is None
        assert web_role(request, "demo") == "writer"
    finally:
        session.rollback()
        session.close()
        engine.dispose()


def test_identity_scope_denies_non_member(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(access_service, "project_uid_for_slug", lambda slug: f"u-{slug}")
    alice = Identity(
        actor_uid="a1",
        handle="alice",
        kind="human",
        token_label="oidc",
        authors=MappingProxyType({"alice": "human"}),
        roles=MappingProxyType({"u-demo": "writer"}),
    )
    with pytest.raises(AccessDeniedError), identity_scope(_request(web_identity=alice), "other"):
        pytest.fail("вход в чужой проект пропущен")
    assert request_identity.current() is None


def test_identity_scope_is_noop_without_oidc() -> None:
    request = _request()
    with identity_scope(request, "demo"):
        assert request_identity.current() is None
    assert web_author(request) == "human:web"
    assert web_role(request, "demo") == "admin"
