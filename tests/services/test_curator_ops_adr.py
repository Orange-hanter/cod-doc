"""ASI-035: операции CURATOR_OPS adr_create, adr_update, relate."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel, ProjectModel
from cod_doc.services import adr_service, question_service, relation_service
from cod_doc.services.curator_ops import CURATOR_OPS, ApplyContext, CuratorOpError
from tests._json import as_json

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

_CTX = ApplyContext()


@pytest.fixture
def ctx(engine_with_schema: Engine) -> Iterator[tuple[Session, int]]:
    with transactional(make_session_factory(engine_with_schema)) as session:
        now = datetime.now(UTC)
        project = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
        project.created = project.updated = now
        session.add(project)
        session.flush()
        yield session, project.row_id


def _adr(session: Session, pid: ProjectId, status: str = "proposed") -> str:
    return adr_service.create(
        session, project_id=pid, title="T", context="c", status=status, author="human:t"
    ).adr_id


def _question(session: Session, pid: ProjectId) -> str:
    return question_service.create(
        session, project_id=pid, title="T", question="Q?", author="human:t"
    ).question_id


@pytest.mark.parametrize("key", ["status", "adr_id"])
def test_adr_create_rejects_status_and_id(ctx: tuple[Session, ProjectId], key: str) -> None:
    session, pid = ctx
    args = {"title": "T", "decision": "d", key: "accepted"}
    with pytest.raises(CuratorOpError):
        CURATOR_OPS["adr_create"].preview(session, pid, args)


def test_adr_create_is_always_proposed(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    args = {"title": "T", "decision": "d"}
    CURATOR_OPS["adr_create"].preview(session, pid, args)
    result = as_json(CURATOR_OPS["adr_create"].apply(session, pid, args, "human:dakh", _CTX))
    row = adr_service.get(session, pid, result["adr_id"])
    assert row is not None and row.status == "proposed"


def test_adr_create_links_question(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    qid = _question(session, pid)
    args = {"title": "T", "decision": "d", "resolves": [f"question:{qid}"]}
    result = CURATOR_OPS["adr_create"].apply(session, pid, args, "human:dakh", _CTX)
    views = relation_service.relations(session, project_id=pid, ref=f"question:{qid}")
    assert any(v.type == "resolved_by" and result["adr_id"] in as_json(str(v)) for v in views), (
        views
    )


def test_adr_update_refuses_non_proposed(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    adr_id = _adr(session, pid, "accepted")
    same = {"adr_id": adr_id, "context": "c"}  # поля совпадают: сервис молча вернул бы строку
    for args in (same, {"adr_id": adr_id, "decision": "новое"}):
        with pytest.raises(CuratorOpError):
            CURATOR_OPS["adr_update"].preview(session, pid, args)
        with pytest.raises(CuratorOpError):
            CURATOR_OPS["adr_update"].apply(session, pid, args, "human:dakh", _CTX)


def test_adr_update_rejects_status_field(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    args = {"adr_id": _adr(session, pid), "status": "accepted"}
    with pytest.raises(CuratorOpError):
        CURATOR_OPS["adr_update"].preview(session, pid, args)


def test_relate_backend_type_is_refused(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    args = {"from_ref": "task:ADO-1", "type": "blocked_by", "to_ref": "task:ADO-2"}
    with pytest.raises(CuratorOpError, match="task_add_dependency"):
        CURATOR_OPS["relate"].preview(session, pid, args)


def test_relate_is_idempotent(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    args = {
        "from_ref": f"question:{_question(session, pid)}",
        "type": "about",
        "to_ref": "code:a.py",
    }
    op = CURATOR_OPS["relate"]
    op.apply(session, pid, args, "human:dakh", _CTX)
    op.apply(session, pid, args, "human:dakh", _CTX)
    session.flush()
    events = session.execute(
        select(ActivityEventModel.kind).where(ActivityEventModel.kind == "relation.added")
    ).all()
    assert len(events) == 1
