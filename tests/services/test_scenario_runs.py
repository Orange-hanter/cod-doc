"""COR-046: подтверждение сценария и прогон — решения человека, сводка по истории."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import event, select

from cod_doc.domain.entities import (
    Priority,
    ScenarioKind,
    ScenarioLinkKind,
    ScenarioRelation,
    ScenarioRunVerdict,
    ScenarioStatus,
    UserStoryStatus,
)
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel, ProjectModel, ScenarioModel
from cod_doc.services import (
    relation_service,
    scenario_run_service,
    scenario_service,
    story_service,
)
from cod_doc.services import story_verification_service as verification
from cod_doc.services.human_decision import HumanDecisionError
from cod_doc.services.scenario_run_service import ScenarioRunError
from tests._json import as_json
from tests._roles import role

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

HUMAN = "human:dakh"
PASSED, FAILED = ScenarioRunVerdict.PASSED, ScenarioRunVerdict.FAILED
NOT_CHECKED = ScenarioRunVerdict.NOT_CHECKED
#: ``cli`` и ``mcp`` журнал считает человеком или системой — праву этого мало.
NOT_HUMANS = ("agent:claude", "cli", "mcp", "human:", "human: ")


class World:
    def __init__(self, session: Session, pid: ProjectId) -> None:
        self.s, self.pid = session, pid

    def story(
        self, sid: str, status: UserStoryStatus = UserStoryStatus.READY, criteria: int = 2
    ) -> None:
        story_service.create(
            self.s, project_id=self.pid, story_id=sid, acted_by=role(self.s, self.pid, "user"),
            narrative=f"story {sid}", priority=Priority.MEDIUM, status=status, author=HUMAN,
            acceptance=[f"criterion {i}" for i in range(criteria)],
        )  # fmt: skip

    def scenario(self, sid: str, *targets: str) -> None:
        scenario_service.create(
            self.s, project_id=self.pid, scenario_id=sid, title=f"T {sid}",
            kind=ScenarioKind.HAPPY_PATH, preconditions="p", expected="e",
            steps=["one", "two"], group_key="g", author="agent:claude",
        )  # fmt: skip
        for target in targets:
            relation_service.relate(
                self.s, project_id=self.pid, from_ref=f"scenario:{sid}", type="verifies",
                to_ref=target, author=HUMAN,
            )  # fmt: skip

    def confirm(self, sid: str) -> None:
        scenario_service.confirm(self.s, project_id=self.pid, scenario_id=sid, author=HUMAN)

    def start(self, sid: str = "US-001", version: str = "1.0", author: str = HUMAN) -> Any:
        return scenario_run_service.start(
            self.s, project_id=self.pid, story_id=sid, app_version=version, author=author
        )

    def mark(
        self, scn: str, verdict: ScenarioRunVerdict, seen: str | None = None, **kw: Any
    ) -> Any:
        args = {"story_id": "US-001", "author": HUMAN, **kw}
        return scenario_run_service.record(
            self.s, project_id=self.pid, scenario_id=scn, verdict=verdict, seen=seen, **args
        )

    def finish(self, sid: str = "US-001") -> Any:
        return scenario_run_service.finish(self.s, project_id=self.pid, story_id=sid, author=HUMAN)

    def get(self, sid: str = "US-001") -> verification.StoryVerification:
        return verification.get(self.s, project_id=self.pid, story_id=sid)

    def check(self, scn: str) -> verification.ScenarioCheck:
        found = verification.scenario(self.s, project_id=self.pid, scenario_id=scn)
        assert found is not None
        return found


@pytest.fixture
def w(engine_with_schema: Any) -> Iterator[World]:
    with transactional(make_session_factory(engine_with_schema)) as session:
        proj = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
        session.add(proj)
        session.flush()
        world = World(session, proj.row_id)
        world.story("US-001")
        world.scenario("SCN-001", "criterion:US-001#0")
        world.scenario("SCN-002", "criterion:US-001#1")
        yield world


# --- право -------------------------------------------------------------------


@pytest.mark.parametrize("author", NOT_HUMANS)
def test_only_a_named_human_confirms_and_records(w: World, author: str) -> None:
    w.start()
    with pytest.raises(HumanDecisionError):
        scenario_service.confirm(w.s, project_id=w.pid, scenario_id="SCN-001", author=author)
    with pytest.raises(HumanDecisionError):
        scenario_service.update(
            w.s, project_id=w.pid, scenario_id="SCN-001", author=author,
            status=ScenarioStatus.CONFIRMED,
        )  # fmt: skip
    with pytest.raises(HumanDecisionError):
        scenario_service.create(
            w.s, project_id=w.pid, title="t", kind=ScenarioKind.HAPPY_PATH, preconditions="p",
            expected="e", steps=["s"], group_key="g", author=author,
            status=ScenarioStatus.CONFIRMED,
        )  # fmt: skip
    with pytest.raises(HumanDecisionError):
        w.start(author=author)
    with pytest.raises(HumanDecisionError):
        w.mark("SCN-001", PASSED, author=author)
    assert not w.check("SCN-001").confirmed


# --- подтверждение -----------------------------------------------------------


@pytest.mark.parametrize(
    "edit",
    [
        lambda s, a: scenario_service.update(s, title="new", **a),
        lambda s, a: scenario_service.update(s, preconditions="new", **a),
        lambda s, a: scenario_service.update(s, expected="new", **a),
        lambda s, a: scenario_service.set_steps(s, steps=["one"], **a),
        lambda s, a: scenario_service.add_step(s, text="three", **a),
    ],
    ids=["title", "preconditions", "expected", "set_steps", "add_step"],
)
def test_text_edit_returns_scenario_to_draft_and_keeps_old_text(w: World, edit: Any) -> None:
    w.confirm("SCN-001")
    before = w.check("SCN-001")
    assert before.confirmed
    assert before.confirmed_by == HUMAN

    edit(w.s, {"project_id": w.pid, "scenario_id": "SCN-001", "author": "agent:claude"})
    after = w.check("SCN-001")
    assert (after.status, after.confirmed) == ("draft", False)
    assert after.confirmed_text == before.text != after.text
    previous = verification.confirmation_to_dict(after)["previous_text"]
    assert previous is not None
    assert previous["title"] == "T SCN-001"
    assert previous["steps"] == ["one", "two"]


def test_edit_outside_the_text_keeps_confirmation(w: World) -> None:
    w.confirm("SCN-001")
    at: dict[str, Any] = {"project_id": w.pid, "scenario_id": "SCN-001", "author": "agent:claude"}
    scenario_service.update(w.s, notes="n", kind=ScenarioKind.ERROR_PATH, **at)
    scenario_service.set_steps(w.s, steps=["one", "two"], **at)
    assert w.check("SCN-001").confirmed


def test_edit_and_confirm_in_one_update_confirms_the_new_text(w: World) -> None:
    w.confirm("SCN-001")
    scenario_service.update(
        w.s, project_id=w.pid, scenario_id="SCN-001", title="new", author=HUMAN,
        status=ScenarioStatus.CONFIRMED,
    )  # fmt: skip
    check = w.check("SCN-001")
    assert check.confirmed
    assert json.loads(check.confirmed_text or "")["title"] == "new"


def test_text_changed_past_the_service_is_not_confirmed(w: World) -> None:
    """Так приходит правка с другой реплики: статус confirmed, текст уже другой."""
    w.confirm("SCN-001")
    w.s.scalars(
        select(ScenarioModel).where(ScenarioModel.scenario_id == "SCN-001")
    ).one().title = "merged"
    w.s.flush()
    assert w.check("SCN-001").status == "confirmed"
    assert not w.check("SCN-001").confirmed

    at: dict[str, Any] = {"project_id": w.pid, "scenario_id": "SCN-001"}
    confirmed = ScenarioStatus.CONFIRMED
    with pytest.raises(HumanDecisionError):
        scenario_service.update(w.s, status=confirmed, author="agent:claude", **at)
    scenario_service.update(w.s, status=confirmed, author=HUMAN, **at)
    assert w.check("SCN-001").confirmed


def test_confirmed_before_cor_046_needs_confirming_again(w: World) -> None:
    model = w.s.scalars(select(ScenarioModel).where(ScenarioModel.scenario_id == "SCN-001")).one()
    model.status = ScenarioStatus.CONFIRMED
    w.s.flush()
    assert not w.check("SCN-001").confirmed
    w.confirm("SCN-001")
    assert w.check("SCN-001").confirmed


def test_repeated_confirm_writes_nothing(w: World) -> None:
    w.confirm("SCN-001")
    w.confirm("SCN-001")
    w.s.flush()
    kinds = w.s.scalars(select(ActivityEventModel.kind)).all()
    assert kinds.count("scenario.confirmed") == 1


def test_retired_scenario_is_not_confirmed(w: World) -> None:
    scenario_service.retire(w.s, project_id=w.pid, scenario_id="SCN-001", author=HUMAN)
    with pytest.raises(scenario_service.ScenarioConfirmationError, match="retired"):
        w.confirm("SCN-001")


# --- прогон ------------------------------------------------------------------


@pytest.mark.parametrize("seen", [None, "", "  "])
def test_failed_needs_what_was_seen(w: World, seen: str | None) -> None:
    w.start()
    with pytest.raises(ScenarioRunError, match="seen"):
        w.mark("SCN-001", FAILED, seen)


def test_second_run_keeps_the_first(w: World) -> None:
    w.start(version="1.0")
    w.mark("SCN-001", FAILED, "500 вместо списка")
    w.finish()
    w.start(version="1.1")
    w.mark("SCN-001", PASSED)
    newest, oldest = verification.runs(w.s, project_id=w.pid, story_id="US-001")
    assert [(r.app_version, r.results[0].verdict, r.results[0].seen) for r in (newest, oldest)] == [
        ("1.1", PASSED, None),
        ("1.0", FAILED, "500 вместо списка"),
    ]
    assert newest.finished_at is None
    assert oldest.finished_at is not None
    assert (w.get().passed, w.get().failed) == (1, 0)


def test_open_run_continues_and_mark_can_be_corrected(w: World) -> None:
    first = w.start()
    w.mark("SCN-001", FAILED, "опечатка")
    assert w.start().uid == first.uid
    run = w.mark("SCN-001", PASSED)
    assert [(r.scenario_id, r.verdict, r.seen) for r in run.results] == [("SCN-001", PASSED, None)]
    with pytest.raises(ScenarioRunError, match=r"1\.0"):
        w.start(version="2.0")


def test_runs_of_two_people_are_separate(w: World) -> None:
    w.start()
    with pytest.raises(ScenarioRunError, match="нет открытого прогона"):
        w.mark("SCN-001", PASSED, author="human:qa")
    assert w.start(author="human:qa").uid != w.start().uid


def test_finished_run_takes_no_marks(w: World) -> None:
    w.start()
    w.finish()
    with pytest.raises(ScenarioRunError, match="нет открытого прогона"):
        w.mark("SCN-001", PASSED)


def test_foreign_scenario_is_refused_with_the_storys_own(w: World) -> None:
    w.scenario("SCN-003")
    w.start()
    with pytest.raises(ScenarioRunError, match="SCN-001, SCN-002"):
        w.mark("SCN-003", PASSED)


def test_result_on_an_older_text_is_outdated(w: World) -> None:
    w.start()
    w.mark("SCN-001", PASSED)
    scenario_service.update(
        w.s, project_id=w.pid, scenario_id="SCN-001", expected="new", author="agent:claude"
    )
    last = w.check("SCN-001").last_result
    assert last is not None
    assert (last.verdict, last.outdated) == (PASSED, True)
    assert as_json(verification.result_to_dict(last))["checked_text"]["expected"] == "e"
    v = w.get()
    assert (v.passed, v.outdated, v.unchecked) == (0, 1, 1)


def test_not_checked_does_not_replace_the_last_result(w: World) -> None:
    w.start()
    w.mark("SCN-001", PASSED)
    w.finish()
    w.start(version="1.1")
    w.mark("SCN-001", NOT_CHECKED)
    assert w.get().passed == 1


# --- сводка ------------------------------------------------------------------


def test_story_is_verified_when_every_scenario_is_confirmed_and_passed(w: World) -> None:
    w.start()
    for scn in ("SCN-001", "SCN-002"):
        w.mark(scn, PASSED)
    assert not w.get().verified  # не подтверждены
    for scn in ("SCN-001", "SCN-002"):
        w.confirm(scn)
    v = w.get()
    assert v.verified
    assert [(s.scenario_id, s.criteria) for s in v.scenarios] == [
        ("SCN-001", [0]),
        ("SCN-002", [1]),
    ]


def test_live_criterion_without_scenario_blocks_and_superseded_does_not(w: World) -> None:
    w.story("US-002", criteria=3)
    # Прежняя таблица scenario_link и сценарий на истории целиком.
    w.scenario("SCN-010", "story:US-002")
    scenario_service.link(
        w.s, project_id=w.pid, scenario_id="SCN-010", to_kind=ScenarioLinkKind.CRITERION,
        to_ref="US-002#0", relation=ScenarioRelation.VERIFIES, author=HUMAN,
    )  # fmt: skip
    v = w.get("US-002")
    assert v.criteria_without_scenario == [1, 2]
    assert [(s.scenario_id, s.criteria) for s in v.scenarios] == [("SCN-010", [0])]
    story_service.set_criterion_superseded(
        w.s,
        project_id=w.pid,
        story_id="US-002",
        position=1,
        superseded_by="US-002#2",
        author=HUMAN,
    )
    assert w.get("US-002").criteria_without_scenario == [2]


def test_retired_scenario_leaves_its_criterion_uncovered(w: World) -> None:
    scenario_service.retire(w.s, project_id=w.pid, scenario_id="SCN-001", author=HUMAN)
    v = w.get()
    assert [s.scenario_id for s in v.scenarios] == ["SCN-002"]
    assert v.criteria_without_scenario == [0]


def test_unverified_lists_open_stories_in_module_order(w: World) -> None:
    for key in ("zeta", "alpha"):  # порядок модулей — порядок создания, не алфавит
        story_service.create_section(
            w.s, project_id=w.pid, key=key, title=key, responsibility=key, author=HUMAN
        )
    w.story("US-002")
    w.story("US-003")
    w.story("US-004", UserStoryStatus.DRAFT)
    for sid, key in (("US-002", "alpha"), ("US-003", "zeta")):
        story_service.assign_section(w.s, project_id=w.pid, story_id=sid, key=key, author=HUMAN)
    rows = verification.unverified(w.s, project_id=w.pid)
    assert [(v.module, v.story_id) for v in rows] == [
        ("zeta", "US-003"), ("alpha", "US-002"), (None, "US-001"),
    ]  # fmt: skip


def test_list_cost_does_not_grow_with_stories(w: World) -> None:
    def queries() -> int:
        seen: list[str] = []
        engine = w.s.get_bind()
        hook = lambda *a: seen.append(a[2])  # noqa: E731
        event.listen(engine, "before_cursor_execute", hook)
        try:
            verification.unverified(w.s, project_id=w.pid)
        finally:
            event.remove(engine, "before_cursor_execute", hook)
        return len(seen)

    few = queries()
    for i in range(10, 20):
        w.story(f"US-0{i}")
        w.scenario(f"SCN-0{i}", f"criterion:US-0{i}#0")
    assert queries() == few


def test_run_leaves_story_and_criteria_alone(w: World) -> None:
    w.start()
    w.mark("SCN-001", PASSED)
    w.finish()
    story = story_service.get(w.s, "US-001", project_id=w.pid)
    assert story is not None
    assert story.status is UserStoryStatus.READY
    assert not any(a.met for a in story_service.list_acceptance(w.s, "US-001", project_id=w.pid))
    w.s.flush()
    kinds = w.s.scalars(
        select(ActivityEventModel.kind)
        .where(ActivityEventModel.kind.like("scenario.run%"))
        .order_by(ActivityEventModel.ts)
    ).all()
    assert kinds == ["scenario.run_started", "scenario.run_recorded", "scenario.run_finished"]
