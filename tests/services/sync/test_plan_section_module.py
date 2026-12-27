"""IDE-009: привязка секции потокового плана к модулю доезжает до другой реплики."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import Priority, TaskType
from cod_doc.infra.db import transactional
from cod_doc.infra.models import PlanSectionModel, StorySectionModel, TaskModel
from cod_doc.services import plan_service, story_service, task_service
from tests.services.sync import _replicas as r
from tests.services.sync.test_restricted_withdraw import _pull, _push

if TYPE_CHECKING:
    from pathlib import Path

    from cod_doc.infra.remote.file import FileRemote


def _add_task(rep: r.Replica, key: str, title: str) -> None:
    with transactional(rep.sf) as s:
        section = plan_service.ensure_module_section(
            s, project_id=rep.project_id, module_key=key, author=r.AUTHOR
        )
        assert section.row_id is not None
        task_service.create(
            s,
            project_id=rep.project_id,
            plan_id=section.plan_id,
            section_id=section.row_id,
            title=title,
            type=TaskType.CHORE,
            priority=Priority.LOW,
            author=r.AUTHOR,
        )


def _modules(rep: r.Replica) -> dict[str, str | None]:
    """Заголовок задачи → ключ модуля её секции."""
    with transactional(rep.sf, commit=False) as s:
        rows = s.execute(
            select(TaskModel.title, StorySectionModel.key)
            .join(PlanSectionModel, PlanSectionModel.row_id == TaskModel.section_id)
            .outerjoin(StorySectionModel, StorySectionModel.row_id == PlanSectionModel.module_id)
        )
        return dict(rows.tuples().all())


@pytest.fixture
def pair(tmp_path: Path) -> tuple[r.Replica, r.Replica, FileRemote]:
    a = r.replica_a(tmp_path)
    b, store = r.replica_b(tmp_path, a), r.remote(tmp_path)
    with transactional(a.sf) as s:
        for key in ("stock", "supply"):
            story_service.create_section(
                s, project_id=a.project_id, key=key, title=key, author=r.AUTHOR
            )
    _push(a, store)
    _pull(b, store)
    return a, b, store


def test_binding_and_merge_reach_the_other_replica(
    pair: tuple[r.Replica, r.Replica, FileRemote],
) -> None:
    a, b, store = pair
    _add_task(a, "stock", "t1")
    _push(a, store)
    _pull(b, store)
    assert _modules(b) == {"t1": "stock"}

    with transactional(a.sf) as s:
        story_service.merge_sections(
            s, project_id=a.project_id, source_key="stock", target_key="supply", author=r.AUTHOR
        )
    _push(a, store)
    _pull(b, store)
    assert _modules(b) == {"t1": "supply"}
    assert r.authored_state(b) == r.authored_state(a)


def test_section_opened_on_both_replicas_converges(
    pair: tuple[r.Replica, r.Replica, FileRemote],
) -> None:
    """Обе реплики завели план и секцию модуля сами: pull не падает, задачи на месте."""
    a, b, store = pair
    _add_task(a, "stock", "ta")
    _add_task(b, "stock", "tb")
    _push(a, store)
    _pull(b, store)
    _push(b, store)
    _pull(a, store)
    assert _modules(a) == _modules(b) == {"ta": "stock", "tb": "stock"}
    assert r.authored_state(b) == r.authored_state(a)
