"""COR-033: места очереди доезжают до другой реплики, вставки в одно место сходятся."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cod_doc.domain.entities import Priority, TaskType, UserStoryStatus
from cod_doc.infra.db import transactional
from cod_doc.services import queue_service, story_service, task_service
from tests._roles import role
from tests.services.sync import _replicas as r
from tests.services.sync.test_restricted_withdraw import _pull, _push

if TYPE_CHECKING:
    from pathlib import Path


def _story(rep: r.Replica, ref: str) -> None:
    with transactional(rep.sf) as s:
        story_service.create(
            s, project_id=rep.project_id, story_id=ref, narrative=ref, section_key="stock",
            acted_by=role(s, rep.project_id, "Owner"), priority=Priority.LOW, author=r.AUTHOR,
            status=UserStoryStatus.READY,
        )  # fmt: skip


def _support(rep: r.Replica, task_id: str) -> None:
    with transactional(rep.sf) as s:
        task_service.create(
            s, project_id=rep.project_id, task_id=task_id, title=task_id, module="stock",
            type=TaskType.CHORE, priority=Priority.LOW, author=r.AUTHOR,
        )  # fmt: skip


def _move(rep: r.Replica, kind: str, ref: str, before: str) -> None:
    with transactional(rep.sf) as s:
        queue_service.move(
            s, project_id=rep.project_id, kind=kind, ref=ref, before=before, author=r.AUTHOR
        )


def _order(rep: r.Replica) -> list[str]:
    with transactional(rep.sf, commit=False) as s:
        return [i.ref for i in queue_service.items(s, project_id=rep.project_id)]


def test_two_replicas_insert_in_the_same_place_and_converge(tmp_path: Path) -> None:
    a = r.replica_a(tmp_path)
    b, store = r.replica_b(tmp_path, a), r.remote(tmp_path)
    with transactional(a.sf) as s:
        story_service.create_section(
            s, project_id=a.project_id, key="stock", title="stock", author=r.AUTHOR
        )
    _story(a, "US-001")
    _story(a, "US-002")
    _support(a, "WRK-001")
    _push(a, store)
    _pull(b, store)
    assert _order(b) == _order(a) == ["US-001", "US-002", "WRK-001"]

    _move(a, "story", "US-002", "story:US-001")
    _move(b, "task", "WRK-001", "story:US-001")
    _push(a, store)
    _pull(b, store)
    _push(b, store)
    _pull(a, store)
    assert _order(a) == _order(b)
    assert sorted(_order(a)[:2]) == ["US-002", "WRK-001"]
    assert _order(a)[2] == "US-001"
    assert r.authored_state(a) == r.authored_state(b)
