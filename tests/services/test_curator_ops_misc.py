"""ASI-037 (RFC 37 §22.2): story_add_criterion, scenario_create, finding_dismiss, revision_annotate."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import (
    EntityKind,
    Priority,
    ScenarioProvenance,
    ScenarioStatus,
)
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel, RevisionModel
from cod_doc.infra.repositories import StoryAcceptanceRepository
from cod_doc.services import (
    approval_service,
    finding_service,
    revision_service,
    scenario_service,
    story_service,
)
from cod_doc.services.curator_ops import CURATOR_OPS, CuratorOpError
from tests._json import as_json
from tests._roles import role
from tests.services.test_curator_ops_contract import _finding, _project, _task_revision

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

_SCENARIO = {
    "title": "Вход по паролю",
    "kind": "happy_path",
    "preconditions": "Пользователь существует",
    "steps": ["Открыть форму", "Ввести пароль"],
    "expected": "Вход выполнен",
    "group_key": "login",
}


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


def test_finding_dismiss_stale_when_no_longer_open(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        uid = _finding(session, pid)
        approval_id = _propose(
            session, pid, "finding_dismiss", {"finding_uid": uid, "reason": "шум"}
        )
        finding_service.reconcile_partition(
            session,
            project_id=pid,
            source="routine",
            source_ref="doc_node_health",
            seen_fingerprints=set(),
            author="routine:x",
        )

        result = _approve(session, pid, approval_id)

        assert result["approval"]["status"] == "expired"


def test_finding_dismiss_requires_reason(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        uid = _finding(session, pid)
        for reason in ("", "  "):
            with pytest.raises(CuratorOpError):
                CURATOR_OPS["finding_dismiss"].preview(
                    session, pid, {"finding_uid": uid, "reason": reason}
                )


def test_revision_annotate_emits_event_scoped_to_entity(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        revision_id, task_id = _task_revision(session, pid)
        args = {"revision_id": revision_id, "summary": "Создана задача", "questions": ["Зачем?"]}
        before = session.execute(
            select(RevisionModel.diff).where(RevisionModel.revision_id == revision_id)
        ).scalar_one()

        _approve(session, pid, _propose(session, pid, "revision_annotate", args))

        session.flush()
        event = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "revision.annotated")
        ).scalar_one()
        assert event.actor_id == "human:dakh"
        assert (event.scope_kind, event.scope_id) == ("task", task_id)
        assert event.payload == {
            "revision_id": revision_id,
            "summary": "Создана задача",
            "questions": ["Зачем?"],
        }
        after = session.execute(
            select(RevisionModel.diff).where(RevisionModel.revision_id == revision_id)
        ).scalar_one()
        assert after == before


def test_revision_annotate_unknown_revision(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        with pytest.raises(CuratorOpError):
            CURATOR_OPS["revision_annotate"].preview(
                session, pid, {"revision_id": "01NOPE", "summary": "x"}
            )


def test_scenario_create_is_draft_llm_provenance(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        result = _approve(session, pid, _propose(session, pid, "scenario_create", dict(_SCENARIO)))
        sid = result["applied"]["scenario_id"]

        scenario = scenario_service.get(session, pid, sid)

        assert scenario is not None
        assert scenario.status == ScenarioStatus.DRAFT
        assert scenario.provenance != ScenarioProvenance.MANUAL
        for key in ("status", "provenance", "scenario_id"):
            with pytest.raises(CuratorOpError):
                CURATOR_OPS["scenario_create"].preview(session, pid, {**_SCENARIO, key: "x"})


def test_story_add_criterion_appends(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        story = story_service.create(
            session,
            project_id=pid,
            story_id="US-001",
            acted_by=role(session, pid, "user"),
            narrative="хочу войти",
            priority=Priority.MEDIUM,
            author="human:t",
            acceptance=["первый"],
        )
        assert story.row_id is not None
        args = {"story_id": "US-001", "criterion": "второй"}

        result = _approve(session, pid, _propose(session, pid, "story_add_criterion", args))

        assert result["applied"]["position"] == 1
        items = StoryAcceptanceRepository(session).list_for_story(story.row_id)
        assert [(a.position, a.criterion) for a in items] == [(0, "первый"), (1, "второй")]
        head = revision_service.head_for_entity(
            session, EntityKind.STORY, story.row_id, project_id=pid
        )
        assert head is not None
        revision = revision_service.get(session, head, project_id=pid)
        assert revision is not None and revision.author == "human:dakh"


def test_registry_has_twenty_ops() -> None:
    assert len(CURATOR_OPS) == 20


@pytest.mark.parametrize(
    ("key", "value"), [("notes", ["a"]), ("notes", {}), ("notes", 1), ("group_key", 1)]
)
def test_scenario_create_rejects_non_string_text(
    engine_with_schema: Engine, key: str, value: object
) -> None:
    """Список от модели не записывается в сценарий как ``"['a']"``."""
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        with pytest.raises(CuratorOpError, match=f"{key} — строка"):
            CURATOR_OPS["scenario_create"].preview(session, pid, {**_SCENARIO, key: value})
