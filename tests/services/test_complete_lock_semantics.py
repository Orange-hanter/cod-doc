"""DEBT-038: ``task_service.complete`` снимает замок checkout сам.

Прежде замок снимал только ``task_release``, и закрытые задачи тех, кто о нём
забыл, числились захваченными. Эталон — строка ``task.checked_out_by`` в БД,
прочитанная прямым SELECT.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.domain.entities import Priority, TaskType
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import PlanModel, PlanSectionModel, ProjectModel, TaskModel
from cod_doc.services import checkout_service, task_service
from tests._task_scope import sole_project_id

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId


def _lock(
    factory: sessionmaker[Session], task_id: str, project_id: ProjectId
) -> tuple[str | None, datetime | None]:
    with transactional(factory) as s:
        row = s.execute(
            select(TaskModel.checked_out_by, TaskModel.checked_out_at).where(
                TaskModel.task_id == task_id, TaskModel.project_id == project_id
            )
        ).one()
        return row.checked_out_by, row.checked_out_at


def test_complete_releases_the_lock_and_release_after_it_is_a_noop(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    now = datetime.now(UTC)
    with transactional(factory) as s:
        proj = ProjectModel(slug="lck", title="LCK", root_path="/tmp/lck", config_json={})
        proj.created = now
        proj.updated = now
        s.add(proj)
        s.flush()
        pid = proj.row_id
        plan = PlanModel(project_id=pid, scope="lck-plan", created=now, last_updated=now)
        s.add(plan)
        s.flush()
        sec = PlanSectionModel(plan_id=plan.row_id, letter="A", title="S", slug="A-S", position=0)
        s.add(sec)
        s.flush()
        task_service.create(
            s,
            project_id=pid,
            plan_id=plan.row_id,
            section_id=sec.row_id,
            task_id="LCK-001",
            title="Lock semantics",
            type=TaskType.FEATURE,
            priority=Priority.MEDIUM,
            author="human:test",
        )

    with transactional(factory) as s:
        checkout_service.checkout(
            s, task_id="LCK-001", agent="claude-x", project_id=sole_project_id(s)
        )
    with transactional(factory) as s:
        task_service.complete(
            s,
            task_id="LCK-001",
            author="claude-x",
            commit_sha="abc1234",
            project_id=sole_project_id(s),
        )

    assert _lock(factory, "LCK-001", pid) == (None, None)

    with transactional(factory) as s:
        released = checkout_service.release(
            s, task_id="LCK-001", agent="claude-x", project_id=sole_project_id(s)
        )
    assert released.idempotent
    assert released.new_status == "done"
