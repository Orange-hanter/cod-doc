"""COR-047: приёмка и возврат истории по итогам проверки сценариев."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import (
    StoryLinkKind,
    StoryRelation,
    TaskStatus,
    TaskType,
    UserStoryStatus,
)
from cod_doc.infra.models import PlanModel, PlanSectionModel, TaskModel
from cod_doc.services import (
    scenario_run_service,
    scenario_service,
    story_decision_service,
    story_service,
)
from cod_doc.services import story_verification_service as verification
from cod_doc.services.human_decision import HumanDecisionError
from cod_doc.services.story_decision_service import StoryDecisionError
from cod_doc.services.story_status_machine import StoryStatusError
from tests.services.test_scenario_runs import FAILED, HUMAN, NOT_CHECKED, PASSED, World, w

if TYPE_CHECKING:
    from cod_doc.domain.entities import UserStory

__all__ = ["w"]
S = UserStoryStatus


def _status(w: World, sid: str = "US-001") -> UserStoryStatus:
    story = story_service.get(w.s, sid, project_id=w.pid)
    assert story is not None
    return story.status


def _set(w: World, *statuses: UserStoryStatus) -> None:
    for status in statuses:
        story_service.update_status(
            w.s, project_id=w.pid, story_id="US-001", new_status=status, author=HUMAN
        )


def _accept(w: World, sid: str = "US-001", author: str = HUMAN) -> UserStory:
    return story_decision_service.accept(w.s, project_id=w.pid, story_id=sid, author=author)


def _back(w: World, reason: str = "замок перезаписан", author: str = HUMAN) -> UserStory:
    return story_decision_service.send_back(
        w.s, project_id=w.pid, story_id="US-001", author=author, reason=reason
    )


def _current(w: World) -> Any:
    return scenario_run_service.current(w.s, project_id=w.pid, story_id="US-001", author=HUMAN)


def _pass_all(w: World) -> None:
    w.start()
    for scn in ("SCN-001", "SCN-002"):
        w.confirm(scn)
        w.mark(scn, PASSED)


def _task(w: World, task_id: str, status: TaskStatus) -> None:
    plan = PlanModel(project_id=w.pid, scope=f"pl-{task_id}", principle="p")
    w.s.add(plan)
    w.s.flush()
    section = PlanSectionModel(plan_id=plan.row_id, letter="A", title="A", slug="a", position=0)
    w.s.add(section)
    w.s.flush()
    w.s.add(
        TaskModel(
            project_id=w.pid, plan_id=plan.row_id, section_id=section.row_id, task_id=task_id,
            title=task_id, status=status.value, type="feature", priority="medium",
        )
    )  # fmt: skip
    w.s.flush()
    story_service.link(
        w.s, project_id=w.pid, story_id="US-001", to_kind=StoryLinkKind.TASK, to_ref=task_id,
        relation=StoryRelation.IMPLEMENTED_BY, author=HUMAN,
    )  # fmt: skip


@pytest.mark.parametrize("before", [(), (S.IN_PROGRESS,), (S.IN_PROGRESS, S.IN_REVIEW)])
def test_checked_story_is_accepted_and_its_run_finished(
    w: World, before: tuple[UserStoryStatus, ...]
) -> None:
    _set(w, *before)
    _task(w, "T-1", TaskStatus.DONE)
    _pass_all(w)
    assert _current(w) is not None
    assert _accept(w).status is S.ACCEPTED
    assert _status(w) is S.ACCEPTED
    assert _current(w) is None


def test_refusal_names_every_blocking_scenario(w: World) -> None:
    w.scenario("SCN-003", "story:US-001")
    w.scenario("SCN-004", "story:US-001")
    w.start()
    for scn in ("SCN-001", "SCN-003", "SCN-004"):
        w.confirm(scn)
    w.mark("SCN-001", PASSED)
    w.mark("SCN-003", FAILED, "пусто")
    w.mark("SCN-004", NOT_CHECKED)
    assert dict(w.get().blockers()) == {
        "SCN-002": ["текст не подтверждён", "не проверен"],
        "SCN-003": ["не работает"],
        "SCN-004": ["не проверен"],
    }
    _set(w, S.IN_PROGRESS, S.IN_REVIEW)
    with pytest.raises(StoryStatusError) as refused:
        _accept(w)
    text = str(refused.value)
    assert "SCN-001" not in text
    assert "SCN-002 — текст не подтверждён, не проверен" in text
    assert "SCN-003 — не работает" in text
    assert "SCN-004 — не проверен" in text
    assert _status(w) is S.IN_REVIEW
    assert _current(w) is not None


def test_refusal_leaves_a_ready_story_where_it_was(w: World) -> None:
    """Отказ приходит до первого шага: иначе история осталась бы на полпути к приёмке."""
    w.start()
    with pytest.raises(StoryStatusError, match="SCN-001"):
        _accept(w)
    assert _status(w) is S.READY


def test_result_on_an_older_text_blocks(w: World) -> None:
    _pass_all(w)
    scenario_service.update(
        w.s, project_id=w.pid, scenario_id="SCN-001", author=HUMAN, expected="другое"
    )
    w.confirm("SCN-001")
    assert w.get().blockers() == [("SCN-001", ["проверен на прежнем тексте"])]


def test_plain_status_change_obeys_the_same_rule(w: World) -> None:
    _set(w, S.IN_PROGRESS, S.IN_REVIEW)
    with pytest.raises(StoryStatusError, match="SCN-001"):
        _set(w, S.ACCEPTED)
    _pass_all(w)
    _set(w, S.ACCEPTED)
    assert _status(w) is S.ACCEPTED


def test_criterion_without_scenario_is_reported_but_does_not_block(w: World) -> None:
    story_service.add_criterion(
        w.s, project_id=w.pid, story_id="US-001", criterion="без сценария", author=HUMAN
    )
    _pass_all(w)
    assert w.get().criteria_without_scenario
    assert _accept(w).status is S.ACCEPTED


def test_open_task_keeps_a_ready_story_from_acceptance(w: World) -> None:
    _pass_all(w)
    _task(w, "T-1", TaskStatus.TODO)
    _task(w, "T-2", TaskStatus.CANCELLED)
    with pytest.raises(StoryDecisionError, match=r"открыты задачи T-1$"):
        _accept(w)
    assert _status(w) is S.READY


@pytest.mark.parametrize("status", [S.DRAFT, S.DEFERRED])
def test_story_outside_work_cannot_be_decided(w: World, status: UserStoryStatus) -> None:
    w.story("US-009", status)
    with pytest.raises(StoryDecisionError, match="US-009"):
        _accept(w, "US-009")


def test_already_accepted_story_stays_and_run_ends(w: World) -> None:
    _pass_all(w)
    _accept(w)
    w.start(version="1.1")
    assert _accept(w).status is S.ACCEPTED
    assert _current(w) is None


@pytest.mark.parametrize("before", [(), (S.IN_PROGRESS, S.IN_REVIEW)])
def test_send_back_keeps_the_reason_and_ends_the_run(
    w: World, before: tuple[UserStoryStatus, ...]
) -> None:
    _set(w, *before)
    w.start()
    assert _back(w).status is S.IN_PROGRESS
    assert _current(w) is None


def test_send_back_needs_a_reason(w: World) -> None:
    with pytest.raises(StoryDecisionError, match="причина"):
        _back(w, "  ")


def test_only_a_named_human_decides(w: World) -> None:
    _pass_all(w)
    for author in ("agent:claude", "cli", "human:"):
        with pytest.raises(HumanDecisionError):
            _accept(w, author=author)
        with pytest.raises(HumanDecisionError):
            _back(w, author=author)
    assert _status(w) is S.READY


# --- баг по нерабочему сценарию ------------------------------------------------


def _bug(w: World, scn: str = "SCN-001", author: str = HUMAN) -> str:
    return story_decision_service.report_bug(
        w.s, project_id=w.pid, story_id="US-001", scenario_id=scn, author=author
    )


def _module(w: World) -> None:
    story_service.create_section(w.s, project_id=w.pid, key="pay", title="Оплата", author=HUMAN)
    story_service.assign_section(w.s, project_id=w.pid, story_id="US-001", key="pay", author=HUMAN)


def test_bug_belongs_to_the_story_and_says_what_was_seen(w: World) -> None:
    _module(w)
    w.start(version="1.9")
    w.mark("SCN-001", FAILED, "замок перезаписан")
    task_id = _bug(w)
    task = next(
        t for t in story_service.list_tasks(w.s, "US-001", project_id=w.pid) if t.task_id == task_id
    )
    assert (task.type, task.status) == (TaskType.BUG, TaskStatus.TODO)
    assert task.title == "SCN-001 не работает: T SCN-001"
    for part in ("1.9", "Ожидалось: e", "Увидели: замок перезаписан"):
        assert part in (task.description or "")
    assert _bug(w) == task_id  # второй раз — тот же
    # баг — открытая задача истории, но сценарием истории он не становится
    assert [s.scenario_id for s in w.get().scenarios] == ["SCN-001", "SCN-002"]


def test_closed_bug_does_not_hide_a_new_failure(w: World) -> None:
    _module(w)
    w.start()
    w.mark("SCN-001", FAILED, "раз")
    first = _bug(w)
    w.s.scalars(select(TaskModel).where(TaskModel.task_id == first)).one().status = TaskStatus.DONE
    w.s.flush()
    assert _bug(w) != first


def test_bug_needs_a_failure_a_module_and_a_human(w: World) -> None:
    w.start()
    with pytest.raises(StoryDecisionError, match="не отмечен"):
        _bug(w)
    w.mark("SCN-001", FAILED, "пусто")
    with pytest.raises(StoryDecisionError, match="нет модуля"):
        _bug(w)
    with pytest.raises(HumanDecisionError):
        _bug(w, author="agent:claude")


# --- список к решению ----------------------------------------------------------


def test_checked_but_not_accepted_story_stays_in_the_list(w: World) -> None:
    def ids(rows: list[Any]) -> list[str]:
        return [v.story_id for v in rows]

    _pass_all(w)
    at = {"project_id": w.pid}
    assert ids(verification.unverified(w.s, **at)) == []
    assert ids(verification.undecided(w.s, **at)) == ["US-001"]
    assert scenario_run_service.open_stories(w.s, project_id=w.pid, author=HUMAN) == {"US-001"}
    assert scenario_run_service.last_version(w.s, project_id=w.pid) == "1.0"
    _accept(w)
    assert ids(verification.undecided(w.s, **at)) == []
    assert scenario_run_service.open_stories(w.s, project_id=w.pid, author=HUMAN) == set()
