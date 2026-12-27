"""COR-055: таймлайн — факт из журнала переходов и прогноз очереди.

События пишутся с явными метками времени, ожидания посчитаны вручную.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import MilestoneHorizon
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel
from cod_doc.services import milestone_service, release_service, timeline_service
from cod_doc.services.plan_service import PlanNotFoundError
from tests.services.test_roadmap_service import _Seed

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.services.timeline_service import TimelinePayload, TimelineTaskPayload

NOW = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)
T0 = datetime(2026, 10, 20, 9, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


@pytest.fixture
def sf(engine_with_schema):  # type: ignore[no-untyped-def]
    return make_session_factory(engine_with_schema)


def _event(seed: _Seed, task_id: str, kind: str, at: datetime, **payload: Any) -> None:
    seed.session.add(
        ActivityEventModel(
            id=str(uuid.uuid4()),
            project_id=seed.project_id,
            ts=at,
            actor_kind="agent",
            actor_id="agent:dakh/claude-code",
            kind=kind,
            scope_kind="task",
            scope_id=task_id,
            payload=payload,
            summary=kind,
        )
    )
    seed.session.flush()


def _checkout(seed: _Seed, task_id: str, at: datetime) -> None:
    _event(seed, task_id, "task.checked_out", at, new_status="in_progress")


def _build(s: Session, seed: _Seed, **kwargs: Any) -> TimelinePayload:
    return timeline_service.build(s, project_id=seed.project_id, now=NOW, with_tasks=True, **kwargs)


def _tasks(payload: TimelinePayload) -> dict[str, TimelineTaskPayload]:
    return {t["task_id"]: t for p in payload["plans"] for t in p.get("tasks", [])}


def _span(start: datetime, end: datetime) -> dict[str, str]:
    return {"start": start.isoformat(), "end": end.isoformat()}


def test_work_is_time_in_progress_not_time_since_creation(sf: sessionmaker[Session]) -> None:
    """Заведена за 10 дней до закрытия; в работе час, пауза в blocked, ещё два часа."""
    with transactional(sf) as s:
        seed = _Seed(s)
        seed.plan("p", "A")
        done = T0 + 6 * HOUR
        seed.task(
            "T-1", "p", "A", status="done", created=T0 - timedelta(days=10), completed_at=done
        )
        _checkout(seed, "T-1", T0)
        _event(
            seed,
            "T-1",
            "task.status_changed",
            T0 + HOUR,
            old_status="in_progress",
            new_status="blocked",
        )
        _event(
            seed,
            "T-1",
            "task.status_changed",
            T0 + 4 * HOUR,
            old_status="blocked",
            new_status="in-progress",
        )
        _event(seed, "T-1", "task.completed", done)
        payload = _build(s, seed)

    (plan,) = payload["plans"]
    assert _tasks(payload)["T-1"]["work"] == [_span(T0, T0 + HOUR), _span(T0 + 4 * HOUR, done)]
    assert (plan["work_hours"], plan["done"], plan["total"]) == (3.0, 1, 1)
    assert plan["last_completed"] == done.isoformat()


@pytest.mark.parametrize("with_instant_checkout", [False, True])
def test_unrecorded_start_is_not_invented(
    sf: sessionmaker[Session], with_instant_checkout: bool
) -> None:
    """Журнала нет, или ``complete`` сделал checkout сам в ту же секунду."""
    with transactional(sf) as s:
        seed = _Seed(s)
        seed.plan("p", "A")
        seed.task("T-1", "p", "A", status="done", created=T0 - 50 * HOUR, completed_at=T0)
        if with_instant_checkout:
            _checkout(seed, "T-1", T0 - timedelta(seconds=1))
            _event(seed, "T-1", "task.completed", T0)
        task = _tasks(_build(s, seed))["T-1"]
    assert (task["work"], task["completed_at"]) == ([], T0.isoformat())


def test_running_task_lasts_until_now_and_abandoned_one_does_not(
    sf: sessionmaker[Session],
) -> None:
    """Отрезок без конца тянется до ``now`` только у задачи, которая и сейчас в работе."""
    with transactional(sf) as s:
        seed = _Seed(s)
        seed.plan("p", "A")
        seed.task("RUN", "p", "A", status="in_progress")
        seed.task("LEFT", "p", "A", status="todo")
        for task_id in ("RUN", "LEFT"):
            _checkout(seed, task_id, T0)
        tasks = _tasks(_build(s, seed))
    assert tasks["RUN"]["work"] == [_span(T0, NOW)]
    assert tasks["LEFT"]["work"] == []


def test_repeated_checkout_continues_the_span(sf: sessionmaker[Session]) -> None:
    with transactional(sf) as s:
        seed = _Seed(s)
        seed.plan("p", "A")
        seed.task("RUN", "p", "A", status="in_progress")
        _checkout(seed, "RUN", T0)
        _checkout(seed, "RUN", T0 + HOUR)
        assert _tasks(_build(s, seed))["RUN"]["work"] == [_span(T0, NOW)]


def _closed_history(seed: _Seed, scope: str) -> None:
    """7 закрытий в каждую из 8 полных недель до ``NOW``: темп — задача в день."""
    monday = datetime(2026, 10, 26, tzinfo=UTC)
    for week in range(8):
        for k in range(7):
            at = monday - timedelta(weeks=week) + timedelta(days=k, hours=1)
            seed.task(f"H-{week}{k}", scope, "A", status="done", created=at, completed_at=at)


def test_forecast_starts_where_the_previous_task_ends(sf: sessionmaker[Session]) -> None:
    with transactional(sf) as s:
        seed = _Seed(s)
        seed.plan("old", "A")
        seed.plan("p", "A")
        _closed_history(seed, "old")
        for i in range(3):
            seed.task(f"T-{i}", "p", "A")
        payload = _build(s, seed)
    tasks = _tasks(payload)
    assert [(tasks[f"T-{i}"]["queue_from"], tasks[f"T-{i}"]["p50"]) for i in range(3)] == [
        ("2026-11-02", "2026-11-03"),
        ("2026-11-03", "2026-11-04"),
        ("2026-11-04", "2026-11-05"),
    ]
    plan, closed = payload["plans"]  # сперва очередь, затем закрытые
    assert (plan["scope"], plan["p50"]) == ("p", "2026-11-05")
    assert (closed["scope"], closed["p50"]) == ("old", None)


def test_plan_with_an_undated_task_has_no_finish(sf: sessionmaker[Session]) -> None:
    """Хвост за горизонтом: «к p50 последней датированной» выдало бы план за законченный."""
    with transactional(sf) as s:
        seed = _Seed(s)
        seed.plan("p", "A")
        _closed_history(seed, "p")
        for i in range(200):  # 26 недель по 7 — 182 задачи
            seed.task(f"T-{i:03}", "p", "A")
        payload = _build(s, seed)
    tasks = _tasks(payload)
    assert tasks["T-181"]["p50"] is not None
    assert tasks["T-182"]["p50"] is None
    assert payload["plans"][0]["p50"] is None


def test_plan_filter_keeps_project_forecast(sf: sessionmaker[Session]) -> None:
    with transactional(sf) as s:
        seed = _Seed(s)
        seed.plan("first", "A")
        seed.plan("second", "A")
        _closed_history(seed, "first")
        seed.task("F-1", "first", "A")
        seed.task("S-1", "second", "A")
        seed.task("S-2", "second", "A", status="cancelled")
        seed.task("S-3", "second", "A", status="backlog")
        whole = _build(s, seed)
        only = _build(s, seed, plan_scope="second")
        with pytest.raises(PlanNotFoundError):
            _build(s, seed, plan_scope="nope")
        assert not s.new and not s.dirty
    assert [p["scope"] for p in only["plans"]] == ["second"]
    assert list(_tasks(only)) == ["S-1"]
    assert _tasks(only)["S-1"] == _tasks(whole)["S-1"]


def test_cycle_leaves_the_facts(sf: sessionmaker[Session]) -> None:
    with transactional(sf) as s:
        seed = _Seed(s)
        seed.plan("p", "A")
        seed.task("DONE", "p", "A", status="done", completed_at=T0)
        seed.task("A-1", "p", "A")
        seed.task("A-2", "p", "A")
        seed.blocks("A-1", "A-2")
        seed.blocks("A-2", "A-1")
        payload = _build(s, seed)
    assert payload["cycle"] is not None and "A-1" in payload["cycle"]
    assert _tasks(payload)["DONE"]["completed_at"] == T0.isoformat()
    assert _tasks(payload)["A-1"]["p50"] is None


def test_releases_come_with_the_facts_for_any_plan(sf: sessionmaker[Session]) -> None:
    """COR-054: точки релизов — у проекта, выбор плана их не сужает."""
    with transactional(sf) as s:
        seed = _Seed(s)
        seed.plan("p", "A")
        for version, at in (("v1.0.0", T0), ("v1.1.0", T0 + 5 * HOUR)):
            release_service.record(
                s, project_id=seed.project_id, version=version, released_at=at, author="t"
            )
        whole = _build(s, seed)
        only = _build(s, seed, plan_scope="p")
    assert [r["version"] for r in whole["releases"]] == ["v1.1.0", "v1.0.0"]
    assert only["releases"] == whole["releases"]


def test_milestone_forecast_is_its_last_required_task(sf: sessionmaker[Session]) -> None:
    """COR-040: дата вехи — позднейшая из дат её открытых задач; без одной — нет даты."""
    with transactional(sf) as s:
        seed = _Seed(s)
        seed.plan("old", "A")
        seed.plan("p", "A", "B")
        _closed_history(seed, "old")
        for n in range(4):
            seed.task(f"A-{n}", "p", "A")
        seed.task("B-1", "p", "B")
        for key, required in (("a", ["p#A"]), ("ab", ["p#A", "p#B"]), ("c", ["old#A"])):
            milestone_service.create(
                s,
                project_id=seed.project_id,
                key=key,
                title=key,
                horizon=MilestoneHorizon.NOW,
                required=[f"plan_section:{key}" for key in required],
                author="t",
            )
        payload = _build(s, seed, plan_scope="p")
        seed.plan("empty", "A")
        milestone_service.update(
            s,
            project_id=seed.project_id,
            key="ab",
            required=["plan_section:p#A", "plan_section:empty#A"],
            author="t",
        )
        later = _build(s, seed)
    tasks = _tasks(payload)
    a, ab, c = payload["milestones"]
    assert a["p50"] == max(str(tasks[f"A-{n}"]["p50"]) for n in range(4))
    assert ab["p50"] == max(str(a["p50"]), str(tasks["B-1"]["p50"]))
    assert ab["p85"] is not None and ab["p50"] is not None and ab["p85"] >= ab["p50"]
    assert (c["reached"], c["p50"]) == (True, None)
    # В пустой секции предсказывать нечего: даты нет у всей вехи.
    assert later["milestones"][1]["p50"] is None
