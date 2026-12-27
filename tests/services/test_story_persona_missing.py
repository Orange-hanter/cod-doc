"""PER-008 (RFC 42 §3.7): рутина story_persona_missing — история без исполнителя,
правило системы без адресата; без справочника ролей — молчание без сверки."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select, update

from cod_doc.infra.db import make_session_factory
from cod_doc.infra.models import FindingModel, UserStoryModel
from cod_doc.services import persona_service, relation_service, story_service
from cod_doc.services import routine_service as routines
from cod_doc.services import story_persona_missing as spm
from cod_doc.services.finding_service import FindingSeed, fingerprint_routine, ingest_findings
from tests._json import as_json
from tests.services.test_relation_service import W

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.engine import Engine

AUTHOR = "human:tester"


@pytest.fixture
def w(engine_with_schema: Engine, tmp_path: Path) -> Iterator[W]:
    # W заводит истории US-007, US-064, US-100 без рёбер ролей.
    with make_session_factory(engine_with_schema)() as session:
        yield W(session, tmp_path)


def _catalog(w: W) -> None:
    for key, kind in (("chef", "human"), ("owner", "human"), ("system", "system")):
        persona_service.create(
            w.s, project_id=w.pid, key=key, title=key.title(), kind=kind, author=AUTHOR
        )


def _run(w: W) -> dict[str, int | bool]:
    return spm.sync(w.s, project_id=w.pid, project_slug="p")


def _state(w: W) -> dict[tuple[str, str], str]:
    """(story_id, kind) → status по партиции рутины."""
    rows = w.s.scalars(
        select(FindingModel).where(FindingModel.source_ref == spm.FINDING_SOURCE_REF)
    )
    return {(str(as_json(f.payload)["story_id"]), str(f.kind)): f.status for f in rows}


def _set(w: W, story: str, acted_by: list[str], concerns: tuple[str, ...] = ()) -> None:
    story_service.set_personas(
        w.s,
        project_id=w.pid,
        story_id=story,
        acted_by=acted_by,
        concerns=concerns,
        author=AUTHOR,
    )


def test_without_catalog_silent_and_closes_nothing(w: W) -> None:
    fp, _ = fingerprint_routine(check_name=spm.NO_ACTOR, scope_kind="story", scope_id="whatever")
    ingest_findings(
        w.s,
        project_id=w.pid,
        source_run_id="seed",
        seeds=[
            FindingSeed(
                fingerprint=fp,
                source="routine",
                source_ref=spm.FINDING_SOURCE_REF,
                kind=spm.NO_ACTOR,
                title="seed",
                severity="minor",
                payload={"story_id": "US-SEED"},
            )
        ],
    )

    assert _run(w) == {"catalog": False, "issues": 0}
    assert _state(w) == {("US-SEED", spm.NO_ACTOR): "open"}


def test_missing_actor_found_then_resolved_by_set_personas(w: W) -> None:
    _catalog(w)
    w.s.execute(
        update(UserStoryModel).where(UserStoryModel.story_id == "US-100").values(status="deferred")
    )
    _run(w)
    # deferred тоже считается: статус не о том, чья история.
    assert _state(w) == {
        ("US-007", spm.NO_ACTOR): "open",
        ("US-064", spm.NO_ACTOR): "open",
        ("US-100", spm.NO_ACTOR): "open",
    }
    body = w.s.scalars(select(FindingModel.body)).first()
    assert body is not None and "cod-doc story personas" in body and "-p p" in body

    _set(w, "US-064", ["chef"])
    _run(w)
    assert _state(w)[("US-064", spm.NO_ACTOR)] == "resolved"
    assert _state(w)[("US-007", spm.NO_ACTOR)] == "open"


def test_system_rule_without_addressee_found_resolved_reopened(w: W) -> None:
    _catalog(w)
    _set(w, "US-007", ["system"], ("owner",))
    _run(w)
    assert ("US-007", spm.RULE_NO_ADDRESSEE) not in _state(w)

    def drop_addressee() -> None:
        relation_service.unrelate(
            w.s,
            project_id=w.pid,
            from_ref="story:US-007",
            type="concerns",
            to_ref="persona:owner",
            author=AUTHOR,
            via_personas=True,
        )

    drop_addressee()
    _run(w)
    assert _state(w)[("US-007", spm.RULE_NO_ADDRESSEE)] == "open"

    _set(w, "US-007", ["system"], ("owner",))
    _run(w)
    assert _state(w)[("US-007", spm.RULE_NO_ADDRESSEE)] == "resolved"

    drop_addressee()
    result = _run(w)
    assert _state(w)[("US-007", spm.RULE_NO_ADDRESSEE)] == "open"
    assert result["reopened"] == 1


def test_human_actor_without_concerns_is_fine(w: W) -> None:
    _catalog(w)
    _set(w, "US-007", ["chef"])
    _run(w)
    assert {sid for sid, _ in _state(w)} == {"US-064", "US-100"}


def test_deleted_story_has_no_finding(w: W) -> None:
    _catalog(w)
    _run(w)
    assert _state(w)[("US-100", spm.NO_ACTOR)] == "open"

    story = w.s.scalars(select(UserStoryModel).where(UserStoryModel.story_id == "US-100")).one()
    w.s.delete(story)
    w.s.flush()
    _run(w)
    assert _state(w)[("US-100", spm.NO_ACTOR)] == "resolved"


def test_in_routine_catalog(w: W) -> None:
    assert routines.__doc__ is not None and "story_persona_missing" in routines.__doc__
    check = routines.CHECK_CATALOG["story_persona_missing"]
    assert check(w.s, w.pid)["findings_count"] == 0  # без справочника
    _catalog(w)
    assert check(w.s, w.pid)["findings_count"] == len(("US-007", "US-064", "US-100"))
