"""Ручной запуск рутины под Bearer-токеном (SYNC-202 на ``author=<routine>``).

``routine_service.run_now`` пишет события от имени рутины
(``actor_id=routine.name``) — так же, как демон-планировщик. Под привязанным
владельцем токена ``activity_service.emit`` сверял этот author с токеном и
падал ``SYNC-202: author 'curator_sweep_nightly' не принадлежит токену
'dakh'``: на удалённом MCP ``routine_run_now`` не работал ни для одной рутины.
Право запуска — роль writer+; запись рутины — её собственная.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel, ProjectModel, RoutineRunModel
from cod_doc.services import request_identity
from cod_doc.services import routine_service as routines
from cod_doc.services.request_identity import AccessDeniedError, Identity

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

UID = "proj-uid-routines"
SLUG = "rt"
ROUTINE = "curator_sweep_nightly"


def _identity(role: str) -> Identity:
    return Identity(
        actor_uid="uid-dakh",
        handle="dakh",
        kind="human",
        token_label="laptop",
        authors={"dakh": "human"} | {"dakh/claude-code": "agent"},
        roles={UID: role},
    )


@contextlib.contextmanager
def _as_member(role: str) -> Iterator[None]:
    with request_identity.bind(_identity(role)):
        request_identity.enter_project(UID, SLUG)
        yield


@pytest.fixture
def factory(engine_with_schema):
    return make_session_factory(engine_with_schema)


@pytest.fixture
def project_id(factory: sessionmaker[Session], tmp_path: Path) -> int:
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectModel(uid=UID, slug=SLUG, title="R", root_path=str(tmp_path), config_json={})
        proj.created = now
        proj.updated = now
        session.add(proj)
        session.flush()
        routines.create(
            session, proj.row_id, name=ROUTINE, check_name="approval_stale", trigger="manual"
        )
        return proj.row_id


def test_writer_runs_routine_under_token(
    factory: sessionmaker[Session], project_id: ProjectId
) -> None:
    with _as_member("writer"), transactional(factory) as session:
        run = routines.run_now(session, project_id, ROUTINE)
    assert run.status == "done"

    with transactional(factory) as session:
        event = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "routine.fired")
        ).scalar_one()
    assert (event.actor_kind, event.actor_id) == ("routine", ROUTINE)
    assert event.payload == {"triggered_by": "dakh"}


def test_binding_restored_after_run(factory: sessionmaker[Session], project_id: ProjectId) -> None:
    """``suspended`` снимает привязку только на прогон: после него чужой author снова отказ."""
    with _as_member("writer"):
        with transactional(factory) as session:
            routines.run_now(session, project_id, ROUTINE)
        with pytest.raises(AccessDeniedError, match="не принадлежит токену"):
            request_identity.check_write(ROUTINE)


@pytest.mark.parametrize("role", ["reader", "responder"])
def test_below_writer_cannot_run(
    factory: sessionmaker[Session], project_id: ProjectId, role: str
) -> None:
    with (
        _as_member(role),
        pytest.raises(AccessDeniedError, match="не позволяет запись"),
        transactional(factory) as session,
    ):
        routines.run_now(session, project_id, ROUTINE)

    with transactional(factory) as session:
        assert session.execute(select(RoutineRunModel)).first() is None
