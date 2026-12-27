"""ASI-014: события assist.* от agent:assist под токеном (RFC 37 §15.5)."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from cod_doc.infra import sync_registry
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel, ProjectModel
from cod_doc.services import activity_service, request_identity
from cod_doc.services.assist_service import audit
from cod_doc.services.assist_service.audit import EventScope
from cod_doc.services.request_identity import AccessDeniedError, Identity

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

UID = "proj-uid-aud"
SLUG = "aud"


def _identity() -> Identity:
    return Identity(
        actor_uid="uid-r",
        handle="rita",
        kind="human",
        token_label="t",
        authors={"rita": "human"},
        roles={UID: "reader"},
    )


@contextlib.contextmanager
def _reader() -> Iterator[None]:
    with request_identity.bind(_identity()):
        request_identity.enter_project(UID, SLUG)
        yield


@pytest.fixture
def factory(engine_with_schema):
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Path) -> int:
    with transactional(factory) as s:
        proj = ProjectModel(uid=UID, slug=SLUG, title="A", root_path=str(tmp_path), config_json={})
        s.add(proj)
        s.flush()
        return proj.row_id


def test_reader_token_can_emit_assist_turn(factory: sessionmaker[Session], pid: ProjectId) -> None:
    with _reader(), transactional(factory) as s:
        with pytest.raises(AccessDeniedError):
            activity_service.emit_for_write(s, pid, "assist.turn", "agent:assist")
        audit.emit(
            s, pid, "assist.turn", scope=EventScope("question", "Q-001"), payload={"turn_no": 1}
        )
    with transactional(factory) as s:
        ev = s.scalars(select(ActivityEventModel)).one()
    assert (ev.kind, ev.actor_id, ev.actor_kind) == ("assist.turn", "agent:assist", "agent")
    assert (ev.scope_kind, ev.scope_id, ev.payload) == ("question", "Q-001", {"turn_no": 1})


def test_binding_restored_after_emit(factory: sessionmaker[Session], pid: ProjectId) -> None:
    with _reader(), transactional(factory) as s:
        before = request_identity.current()
        audit.emit(s, pid, "assist.opened", scope=EventScope("project", SLUG), payload={})
        assert request_identity.current() is before
        assert request_identity.current_role() == "reader"


def test_emit_rejects_non_assist_kind(factory: sessionmaker[Session], pid: ProjectId) -> None:
    with _reader(), transactional(factory) as s:
        with pytest.raises(ValueError, match="assist"):
            audit.emit(s, pid, "doc.updated", scope=EventScope("project", SLUG), payload={})
        assert request_identity.current_role() == "reader"


def test_as_assistant_suspends_and_restores() -> None:
    with _reader():
        with audit.as_assistant():
            assert request_identity.current() is None
        assert request_identity.current_role() == "reader"


@pytest.mark.parametrize(
    ("target_kind", "ref", "expected"),
    [
        ("question", "Q-001", ("question", "Q-001")),
        ("adr", "ADR-001", ("adr", "ADR-001")),
        ("task", "ASI-001", ("task", "ASI-001")),
        ("plan", "assist-2026-11", ("plan", "assist-2026-11")),
        ("story", "STO-001", ("story", "STO-001")),
        ("finding", "F-1", ("finding", "F-1")),
        ("document", "rfc-37", ("doc", "rfc-37")),
        ("section", "rfc-37#intro", ("section", "rfc-37#intro")),
        ("project", "x", ("project", SLUG)),
        ("curator_item", "x", ("project", SLUG)),
        ("revision", "42", ("project", SLUG)),
    ],
)
def test_scope_follows_target(target_kind: str, ref: str, expected: tuple[str, str]) -> None:
    scope = audit.scope_for(target_kind, ref, project_scope_id=SLUG)
    assert (scope.kind, scope.id) == expected


def test_scope_for_unknown_target_raises() -> None:
    with pytest.raises(ValueError, match="nope"):
        audit.scope_for("nope", "x", project_scope_id=SLUG)


def test_assist_events_are_shippable_by_registry() -> None:
    def cls(scope_kind: str) -> sync_registry.SyncClass:
        return sync_registry.row_class(
            "activity_event", {"kind": "assist.turn", "scope_kind": scope_kind, "scope_id": "x"}
        )

    assert cls("question") is not sync_registry.SyncClass.LOCAL
    assert cls("assist_session") is sync_registry.SyncClass.LOCAL
