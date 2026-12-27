"""ASI-036 (RFC 37 §22.2): операции task_create, task_update, task_add_dependency."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import EntityKind, Priority, TaskStatus, TaskType
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel
from cod_doc.services import approval_service, revision_service, task_service
from cod_doc.services.curator_ops import CURATOR_OPS, ApplyContext, CuratorOpError
from tests._json import as_json
from tests.services.test_task_create import _seed_plan

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

_CREATE = {
    "plan_scope": "p-plan",
    "section_letter": "a",
    "title": "Новая задача",
    "type": "feature",
    "priority": "high",
}


def _task(session: Session, pid: ProjectId, plan: int, sec: int, tid: str, title: str) -> None:
    task_service.create(
        session,
        project_id=pid,
        plan_id=plan,
        section_id=sec,
        title=title,
        type=TaskType.FEATURE,
        priority=Priority.MEDIUM,
        author="human:t",
        task_id=tid,
        description="old d",
        acceptance="old a",
    )


def _propose(session: Session, pid: ProjectId, op: str, args: dict[str, Any]) -> str:
    spec = CURATOR_OPS[op]
    result = approval_service.request_doc_patch(
        session,
        pid,
        op=op,
        args=args,
        diff=spec.preview(session, pid, args),
        rationale="тест",
        base_revision_id=spec.head(session, pid, args),
    )
    assert result.approval is not None
    return result.approval.approval_id


def _approve(session: Session, pid: ProjectId, approval_id: str) -> dict[str, Any]:
    return as_json(
        approval_service.resolve(
            session, pid, approval_id, decision="approve", resolved_by="human:dakh"
        )
    )


@pytest.mark.parametrize("field", ["priority", "status", "assignee", "title"])
def test_task_update_rejects_field_outside_allowlist(
    engine_with_schema: Engine, field: str
) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid, plan, sec = _seed_plan(session)
        _task(session, pid, plan, sec, "PLN-001", "Первая")
        args = {"task_id": "PLN-001", "description": "new", field: "x"}
        with pytest.raises(CuratorOpError):
            CURATOR_OPS["task_update"].preview(session, pid, args)


def test_task_create_resolves_plan_and_section(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid, plan, sec = _seed_plan(session)
        op = CURATOR_OPS["task_create"]
        result = as_json(op.apply(session, pid, dict(_CREATE), "human:dakh", ApplyContext()))
        task = task_service.get(session, result["task_id"], project_id=pid)
        assert task is not None
        assert (task.plan_id, task.section_id) == (plan, sec)
        assert task.status == TaskStatus.TODO

        with pytest.raises(CuratorOpError, match="A"):
            op.preview(session, pid, {**_CREATE, "section_letter": "Z"})


def test_task_create_refuses_duplicate_title(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid, plan, sec = _seed_plan(session)
        _task(session, pid, plan, sec, "PLN-001", "Новая задача")
        with pytest.raises(CuratorOpError, match="PLN-001"):
            CURATOR_OPS["task_create"].preview(session, pid, dict(_CREATE))


def test_task_create_rejects_status_and_assignee(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid, _, _ = _seed_plan(session)
        for key in ("status", "assignee", "task_id"):
            with pytest.raises(CuratorOpError):
                CURATOR_OPS["task_create"].preview(session, pid, {**_CREATE, key: "x"})


def test_task_add_dependency_requires_note(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid, plan, sec = _seed_plan(session)
        _task(session, pid, plan, sec, "PLN-001", "Первая")
        _task(session, pid, plan, sec, "PLN-002", "Вторая")
        args = {"task_id": "PLN-002", "blocker_task_id": "PLN-001", "note": "  "}
        with pytest.raises(CuratorOpError):
            CURATOR_OPS["task_add_dependency"].preview(session, pid, args)


def test_task_add_dependency_cycle(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid, plan, sec = _seed_plan(session)
        _task(session, pid, plan, sec, "PLN-001", "Первая")
        _task(session, pid, plan, sec, "PLN-002", "Вторая")
        task_service.add_dependency(
            session,
            project_id=pid,
            task_id="PLN-002",
            blocker_task_id="PLN-001",
            note="нужен API",
            author="human:t",
        )
        op = CURATOR_OPS["task_add_dependency"]
        with pytest.raises(CuratorOpError):
            op.preview(
                session, pid, {"task_id": "PLN-001", "blocker_task_id": "PLN-002", "note": "n"}
            )
        with pytest.raises(CuratorOpError):  # то же ребро с той же мотивацией — нет изменений
            op.preview(
                session,
                pid,
                {"task_id": "PLN-002", "blocker_task_id": "PLN-001", "note": "нужен API"},
            )


def test_task_update_two_fields_one_stale_check(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid, plan, sec = _seed_plan(session)
        _task(session, pid, plan, sec, "PLN-001", "Первая")
        args = {"task_id": "PLN-001", "description": "new d", "acceptance": "new a"}
        row = task_service.get(session, "PLN-001", project_id=pid)
        assert row is not None and row.row_id is not None
        before = len(
            revision_service.list_for_entity(session, EntityKind.TASK, row.row_id, project_id=pid)
        )

        result = _approve(session, pid, _propose(session, pid, "task_update", args))

        assert result["approval"]["status"] == "approved"
        revs = revision_service.list_for_entity(
            session, EntityKind.TASK, row.row_id, project_id=pid
        )
        assert len(revs) == before + 2
        assert {r.author for r in revs[-2:]} == {"human:dakh"}
        session.flush()
        kinds = set(
            session.execute(
                select(ActivityEventModel.kind).where(ActivityEventModel.actor_id == "human:dakh")
            ).scalars()
        )
        assert {"task.description_updated", "task.acceptance_updated"} <= kinds


def test_task_update_expires_after_foreign_edit(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid, plan, sec = _seed_plan(session)
        _task(session, pid, plan, sec, "PLN-001", "Первая")
        args = {"task_id": "PLN-001", "description": "new d", "acceptance": "new a"}
        approval_id = _propose(session, pid, "task_update", args)
        task_service.update_acceptance(
            session, project_id=pid, task_id="PLN-001", new_acceptance="чужое", author="human:other"
        )

        result = _approve(session, pid, approval_id)

        assert result["approval"]["status"] == "expired"
