"""COR-046: подтверждение и прогон доезжают до другой реплики, одна отметка — одна строка."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cod_doc.domain.entities import (
    Priority,
    ScenarioKind,
    ScenarioRunVerdict,
    UserStoryStatus,
)
from cod_doc.infra.db import transactional
from cod_doc.services import (
    relation_service,
    scenario_run_service,
    scenario_service,
    story_service,
)
from cod_doc.services import story_verification_service as verification
from tests._json import as_json
from tests._roles import role
from tests.services.sync import _replicas as r
from tests.services.sync.test_restricted_withdraw import _pull, _push

if TYPE_CHECKING:
    from pathlib import Path


def _seed(rep: r.Replica) -> None:
    with transactional(rep.sf) as s:
        pid = rep.project_id
        story_service.create(
            s, project_id=pid, story_id="US-001", narrative="n", priority=Priority.LOW,
            acted_by=role(s, pid, "Owner"), author=r.AUTHOR, status=UserStoryStatus.READY,
            acceptance=["c"],
        )  # fmt: skip
        scenario_service.create(
            s, project_id=pid, scenario_id="SCN-001", title="t", kind=ScenarioKind.HAPPY_PATH,
            preconditions="p", expected="e", steps=["one"], group_key="g", author=r.AUTHOR,
        )  # fmt: skip
        relation_service.relate(
            s, project_id=pid, from_ref="scenario:SCN-001", type="verifies",
            to_ref="criterion:US-001#0", author=r.AUTHOR,
        )  # fmt: skip


def _mark(rep: r.Replica, verdict: ScenarioRunVerdict, seen: str | None = None) -> None:
    with transactional(rep.sf) as s:
        scenario_run_service.record(
            s, project_id=rep.project_id, story_id="US-001", scenario_id="SCN-001",
            verdict=verdict, seen=seen, author=r.AUTHOR,
        )  # fmt: skip


def _view(rep: r.Replica) -> dict[str, Any]:
    with transactional(rep.sf, commit=False) as s:
        at: dict[str, Any] = {"project_id": rep.project_id, "story_id": "US-001"}
        return as_json(
            verification.verification_to_dict(verification.get(s, **at), verification.runs(s, **at))
        )


def test_run_reaches_the_other_replica_and_double_mark_converges(tmp_path: Path) -> None:
    a = r.replica_a(tmp_path)
    b, store = r.replica_b(tmp_path, a), r.remote(tmp_path)
    _seed(a)
    with transactional(a.sf) as s:
        scenario_service.confirm(s, project_id=a.project_id, scenario_id="SCN-001", author=r.AUTHOR)
        scenario_run_service.start(
            s, project_id=a.project_id, story_id="US-001", app_version="1.0", author=r.AUTHOR
        )
    _push(a, store)
    _pull(b, store)
    assert _view(b) == _view(a)
    assert _view(b)["confirmed"] == 1

    _mark(a, ScenarioRunVerdict.FAILED, "пусто")
    _mark(b, ScenarioRunVerdict.PASSED)
    _push(a, store)
    _pull(b, store)
    _push(b, store)
    _pull(a, store)
    assert len(_view(a)["runs"][0]["results"]) == 1
    assert _view(a) == _view(b)
    assert r.authored_state(a) == r.authored_state(b)
