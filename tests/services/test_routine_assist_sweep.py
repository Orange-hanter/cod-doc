"""ASI-026: рутина assist_sweep в каталоге проверок."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from cod_doc.domain.entities import AssistAccessLevel
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import routine_service as routines
from cod_doc.services.assist_service import store

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

COUNTERS = {
    "closed",
    "abandoned",
    "deleted_sessions",
    "deleted_steps",
    "trimmed_evidence",
    "interrupted",
}


def _project(s: Session) -> ProjectId:
    p = ProjectModel(slug="rt", title="rt", root_path="/tmp/rt", config_json={})
    s.add(p)
    s.flush()
    return p.row_id


def test_check_is_registered_and_runs(engine_with_schema: Engine) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as s:
        pid = _project(s)
        routines.create(s, pid, name="sweep", check_name="assist_sweep", trigger="manual")
        assert routines.run_now(s, pid, "sweep").status == "done"
        result = routines.CHECK_CATALOG["assist_sweep"](s, pid)
        assert set(result) == COUNTERS
        assert not any(result.values())


def test_check_skips_when_assistant_is_off(engine_with_schema: Engine) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as s:
        pid = _project(s)
        store.upsert_policy(
            s,
            pid,
            values={"access_level": AssistAccessLevel.OFF},
            changed_by="human:op",
            now=datetime.now(UTC),
        )
        assert routines.CHECK_CATALOG["assist_sweep"](s, pid) == {"skipped": "assist disabled"}
