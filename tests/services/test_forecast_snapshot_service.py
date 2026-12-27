"""COR-056: снимок прогноза — кто его пишет и с чем сравнивается факт."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select

from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel, ForecastSnapshotModel, RevisionModel
from cod_doc.services import (
    event_wiring,
    forecast_snapshot_service,
    plan_service,
    queue_service,
    roadmap_service,
    routine_service,
    timeline_service,
)
from tests.services.test_roadmap_service import _Seed

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

DAY = timedelta(days=1)


@pytest.fixture
def s(engine_with_schema: Engine) -> Iterator[Session]:
    event_wiring.install()
    with transactional(make_session_factory(engine_with_schema)) as session:
        yield session


def _project(s: Session, now: datetime) -> _Seed:
    """Планы a и b по две открытые задачи; темп — 7 закрытий в неделю."""
    seed = _Seed(s)
    for scope in ("a", "b", "old"):
        seed.plan(scope, "A")
    monday = (now - timedelta(days=now.weekday())).replace(hour=1)
    for week in range(1, 9):
        for k in range(7):
            at = monday - timedelta(weeks=week) + timedelta(days=k)
            seed.task(f"H-{week}{k}", "old", "A", status="done", created=at, completed_at=at)
    for scope in ("a", "b"):
        for n in (1, 2):
            seed.task(f"{scope.upper()}-{n}", scope, "A")
    return seed


def _snapshots(s: Session) -> list[ForecastSnapshotModel]:
    s.flush()
    return list(s.scalars(select(ForecastSnapshotModel).order_by(ForecastSnapshotModel.asof)))


def _save(s: Session, seed: _Seed, at: datetime, dates: dict[str, Any], *, replan: bool) -> None:
    s.add(
        ForecastSnapshotModel(
            project_id=seed.project_id,
            taken_at=at,
            asof=at.date(),
            replan=replan,
            payload_json={k: [str(at.date()), str(v)] for k, v in dates.items()},
        )
    )
    s.flush()


def _tasks(s: Session, seed: _Seed, now: datetime) -> dict[str, Any]:
    built = timeline_service.build(s, project_id=seed.project_id, now=now, with_tasks=True)
    return {t["task_id"]: t for p in built["plans"] for t in p["tasks"]}


def test_routine_takes_one_snapshot_a_day_without_findings(s: Session) -> None:
    now = datetime.now(UTC)
    seed = _project(s, now)
    routine = routine_service.create(
        s, seed.project_id, name="fc", check_name="forecast_snapshot", cron="0 6 * * 1"
    )
    for _ in range(2):
        run = routine_service.run_now(s, seed.project_id, routine.name)
        assert (run.status, run.findings_count) == ("done", 0)
    (row,) = _snapshots(s)
    assert row.replan is False
    roadmap = roadmap_service.build(s, project_id=seed.project_id, asof=now.date())
    assert {k: v[1] for k, v in row.payload_json.items()} == {
        r.task_id: str(r.p50) for r in roadmap.forecast.rows
    }


def test_moving_the_queue_starts_a_new_plan(s: Session) -> None:
    now = datetime.now(UTC)
    seed = _project(s, now)
    assert forecast_snapshot_service.take(s, seed.project_id, now=now)
    before = _snapshots(s)[0].payload_json

    queue_service.move(s, project_id=seed.project_id, kind="plan", ref="b", position=1, author="t")
    (row,) = _snapshots(s)  # тот же день — тот же снимок, но новый порядок
    assert row.replan is True
    assert row.payload_json["B-1"][1] < before["B-1"][1]

    s.delete(row)
    plan_service.move_plan(s, project_id=seed.project_id, plan_scope="a", before="b", author="t")
    assert _snapshots(s)[0].payload_json == before


def test_move_to_the_same_place_takes_no_snapshot(s: Session) -> None:
    seed = _project(s, datetime.now(UTC))
    queue_service.move(s, project_id=seed.project_id, kind="plan", ref="a", position=1, author="t")
    assert _snapshots(s) == []


def test_cycle_and_empty_forecast_do_not_break_a_move(s: Session) -> None:
    seed = _Seed(s)
    for scope in ("a", "b"):
        seed.plan(scope, "A")
        seed.task(f"{scope.upper()}-1", scope, "A")
    move: dict[str, Any] = {
        "project_id": seed.project_id,
        "kind": "plan",
        "author": "t",
        "position": 1,
    }
    queue_service.move(s, ref="b", **move)  # истории нет — дат нет
    seed.blocks("A-1", "B-1")
    seed.blocks("B-1", "A-1")
    queue_service.move(s, ref="a", **move)
    assert _snapshots(s) == []


def test_reading_writes_nothing(s: Session) -> None:
    now = datetime.now(UTC)
    seed = _project(s, now)
    forecast_snapshot_service.take(s, seed.project_id, now=now)
    tables = (ForecastSnapshotModel, RevisionModel, ActivityEventModel)

    def counts() -> list[int | None]:
        return [s.scalar(select(func.count()).select_from(t)) for t in tables]

    before = counts()
    timeline_service.build(s, project_id=seed.project_id, now=now + 3 * DAY, with_tasks=True)
    roadmap_service.build(s, project_id=seed.project_id, asof=now.date() + 3 * DAY)
    assert not s.new and not s.dirty
    assert counts() == before


def test_plan_is_the_first_date_since_the_last_move(s: Session) -> None:
    now = datetime(2026, 11, 20, 12, tzinfo=UTC)
    seed = _project(s, now)
    d = date(2026, 11, 1)
    _save(s, seed, now - 9 * DAY, {"A-1": d}, replan=True)
    _save(s, seed, now - 6 * DAY, {"A-1": d + DAY}, replan=True)
    _save(s, seed, now - 3 * DAY, {"A-1": d + 5 * DAY, "A-2": d + 6 * DAY}, replan=False)
    tasks = _tasks(s, seed, now)
    assert tasks["A-1"]["planned"] == {
        "asof": "2026-11-14",
        "start": "2026-11-14",
        "p50": "2026-11-02",
    }
    assert tasks["A-2"]["planned"]["asof"] == "2026-11-17"  # заведена после перестановки
    assert tasks["B-1"]["planned"] is None
    late = date.fromisoformat(tasks["A-1"]["p50"]) - date(2026, 11, 2)
    assert tasks["A-1"]["shift_days"] == late.days > 0


def test_closed_task_keeps_the_plan_it_was_closed_with(s: Session) -> None:
    now = datetime(2026, 11, 20, 12, tzinfo=UTC)
    seed = _project(s, now)
    closed = now - 4 * DAY
    seed.task("A-9", "a", "A", status="done", created=now - 20 * DAY, completed_at=closed)
    _save(s, seed, now - 9 * DAY, {"A-9": closed.date() + 2 * DAY}, replan=True)
    _save(s, seed, now - 1 * DAY, {"A-1": date(2026, 11, 21)}, replan=True)
    task = _tasks(s, seed, now)["A-9"]
    assert task["planned"]["asof"] == "2026-11-11"
    assert task["shift_days"] == -2


def test_plan_shift_ignores_tasks_added_later(s: Session) -> None:
    """a: A-1 по плану позже всех на 3 дня; A-2 без плана и дальше в очереди."""
    now = datetime(2026, 11, 20, 12, tzinfo=UTC)
    seed = _project(s, now)
    p50 = date.fromisoformat(_tasks(s, seed, now)["A-1"]["p50"])
    _save(s, seed, now - DAY, {"A-1": p50 - 3 * DAY}, replan=True)
    built = timeline_service.build(s, project_id=seed.project_id, now=now)
    plan = next(p for p in built["plans"] if p["scope"] == "a")
    assert plan["planned"] is not None and plan["shift_days"] == 3
    assert next(p for p in built["plans"] if p["scope"] == "b")["planned"] is None
