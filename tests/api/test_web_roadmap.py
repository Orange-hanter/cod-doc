"""ROAD-007/008, ADO-137, COR-055 (RFC 36 §3.5): дорожная карта и таймлайн плана.

Тесты разметки, не вёрстки: порядок строк, данные таймлайна, подписи (C-19),
перестановка планов htmx. Раскладку шкалы считает браузер — там её и проверяют.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from sqlalchemy import select, update

from cod_doc.cli import main
from cod_doc.config import Config
from cod_doc.domain.entities import TaskStatus
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.infra.models import (
    ActivityEventModel,
    DependencyModel,
    PlanModel,
    PlanSectionModel,
    ReleaseModel,
    TaskModel,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session, sessionmaker

SLUG = "webroad"


def _cli(args: list[str]) -> None:
    result = CliRunner().invoke(main, args, env={"FORCE_COLOR": ""})
    assert result.exit_code == 0, result.output


def _factory() -> tuple[sessionmaker[Session], Engine]:
    entry = Config.load().get_project(SLUG)
    assert entry is not None
    return db_for_entry(entry)


def _seed(*, closed_weeks: int) -> None:
    """Планы alpha и beta; в каждом открытые задачи; закрытые — по одной в неделю."""
    for scope in ("alpha", "beta"):
        _cli(["plan", "create", scope, "-p", SLUG, "--principle", f"{scope} work"])
        _cli(["plan", "section", "create", scope, "A", "Main", "-p", SLUG])
    factory, engine = _factory()
    try:
        with transactional(factory) as s:
            ids = {
                scope: (plan_id, section_id)
                for scope, plan_id, section_id in s.execute(
                    select(PlanModel.scope, PlanModel.row_id, PlanSectionModel.row_id).join(
                        PlanSectionModel, PlanSectionModel.plan_id == PlanModel.row_id
                    )
                ).all()
            }
            project_id = s.scalar(select(PlanModel.project_id).limit(1))
            now = datetime.now(UTC)
            rows: list[tuple[str, str, str, datetime | None]] = [
                ("AL-1", "alpha", "todo", None),
                ("AL-2", "alpha", "in_progress", None),
            ]
            rows += [("BE-1", "beta", "todo", None), ("BE-2", "beta", "todo", None)]
            rows += [
                (f"DN-{w}", "alpha", "done", now - timedelta(weeks=w + 1))
                for w in range(closed_weeks)
            ]
            for task_id, scope, status, completed in rows:
                stamp = completed - timedelta(days=2) if completed else now
                s.add(
                    TaskModel(
                        project_id=project_id,
                        task_id=task_id,
                        plan_id=ids[scope][0],
                        section_id=ids[scope][1],
                        title=f"title {task_id}",
                        status=status,
                        type="feature",
                        priority="medium",
                        created=stamp,
                        last_updated=stamp,
                        completed_at=completed,
                    )
                )
    finally:
        engine.dispose()


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    root = tmp_path / SLUG
    root.mkdir()
    _cli(["project", "add", str(root), "--name", SLUG])
    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


def _queue_order(html: str) -> list[str]:
    return re.findall(r'<tr data-task="([^"]+)">', html)


def _timeline(html: str) -> dict[str, Any]:
    found = re.search(r'<script type="application/json" class="tl-data">(.*?)</script>', html, re.S)
    assert found is not None
    data: dict[str, Any] = json.loads(found.group(1))
    return data


def _record_work(task_id: str, start: datetime) -> None:
    """Событие checkout: ``_seed`` пишет задачи моделью, журнала у них нет."""
    factory, engine = _factory()
    try:
        with transactional(factory) as s:
            s.add(
                ActivityEventModel(
                    id=str(uuid.uuid4()),
                    project_id=s.scalar(select(PlanModel.project_id).limit(1)),
                    ts=start,
                    actor_kind="agent",
                    actor_id="agent:dakh/claude-code",
                    kind="task.checked_out",
                    scope_kind="task",
                    scope_id=task_id,
                    payload={"new_status": "in_progress"},
                    summary="checkout",
                )
            )
    finally:
        engine.dispose()


def _assert_no_deadline_wording(html: str) -> None:
    """C-19: «срок» только в отрицании «не срок(и)», «дедлайн» — нигде."""
    text = re.sub(r"<[^>]+>", " ", html).lower()
    assert "дедлайн" not in text
    assert "deadline" not in text.replace("not deadlines", "")
    for match in re.finditer(r"срок", text):
        assert text[max(0, match.start() - 3) : match.start()] == "не ", text[
            match.start() - 40 : match.end() + 10
        ]


def test_roadmap_page_shows_queue_and_forecast(client: TestClient) -> None:
    _seed(closed_weeks=6)
    page = client.get(f"/p/{SLUG}/roadmap")
    assert page.status_code == 200
    html = page.text
    assert 'href="/p/webroad/roadmap"' in html  # вкладка
    assert _queue_order(html) == ["AL-2", "AL-1", "BE-1", "BE-2"]
    assert "cod_doc_timeline.js?v=" in html
    view = _timeline(html)
    assert [g["key"] for g in view["groups"]] == ["alpha", "beta"]
    beta = view["groups"][1]
    assert [t["id"] for t in beta["tasks"]] == ["BE-1", "BE-2"]
    assert all(t["p"] is not None and t["w"] == [] for t in beta["tasks"])
    _assert_no_deadline_wording(html)


def test_thin_history_gives_order_without_dates_and_says_why(client: TestClient) -> None:
    _seed(closed_weeks=0)
    html = client.get(f"/p/{SLUG}/roadmap").text
    assert _queue_order(html) == ["AL-2", "AL-1", "BE-1", "BE-2"]
    assert all(t["p"] is None for g in _timeline(html)["groups"] for t in g["tasks"])
    assert "без даты" in html
    assert "показан только порядок" in html


def test_timeline_draws_recorded_work_not_time_since_creation(client: TestClient) -> None:
    """COR-055: DN-0 заведена за двое суток до закрытия, в работе была три часа."""
    _seed(closed_weeks=2)
    html = client.get(f"/p/{SLUG}/roadmap").text
    before = {t["id"]: t for t in _timeline(html)["groups"][0]["tasks"]}
    closed = before["DN-0"]["e"]
    assert (before["DN-0"]["w"], before["DN-1"]["w"]) == ([], [])  # начала нет — отрезка нет

    start = datetime.fromtimestamp(closed, UTC) - timedelta(hours=3)
    _record_work("DN-0", start)
    after = {
        t["id"]: t for t in _timeline(client.get(f"/p/{SLUG}/roadmap").text)["groups"][0]["tasks"]
    }
    assert after["DN-0"]["w"] == [[closed - 3 * 3600, closed]]
    assert after["DN-1"]["w"] == []


def test_closed_plan_stays_reachable(client: TestClient) -> None:
    """COR-055: план без открытых задач — в данных, на экране за тумблером «Закрытые»."""
    _seed(closed_weeks=2)
    factory, engine = _factory()
    try:
        with transactional(factory) as s:
            for task in s.scalars(select(TaskModel).where(TaskModel.task_id.like("BE-%"))):
                task.status = TaskStatus.DONE
                task.completed_at = datetime.now(UTC)
    finally:
        engine.dispose()
    html = client.get(f"/p/{SLUG}/roadmap").text
    assert [(g["key"], g["open"]) for g in _timeline(html)["groups"]] == [
        ("alpha", True),
        ("beta", False),
    ]
    assert "Закрытые: 1" in html


def test_move_plan_via_htmx_redraws_and_records(client: TestClient) -> None:
    _seed(closed_weeks=6)
    response = client.post(
        f"/p/{SLUG}/roadmap/plans/beta/move",
        data={"direction": "up"},
        headers={"HX-Request": "true"},
    )
    assert response.status_code == 200
    assert response.text.lstrip().startswith('<div id="roadmap-body">')
    assert _queue_order(response.text) == ["AL-2", "BE-1", "BE-2", "AL-1"]

    factory, engine = _factory()
    try:
        with transactional(factory) as s:
            authors = s.scalars(
                select(ActivityEventModel.actor_id).where(ActivityEventModel.kind == "plan.moved")
            ).all()
    finally:
        engine.dispose()
    assert len(authors) == 1


def test_move_plan_without_htmx_redirects(client: TestClient) -> None:
    _seed(closed_weeks=6)
    response = client.post(
        f"/p/{SLUG}/roadmap/plans/alpha/move",
        data={"direction": "down", "backlog": "true"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/p/{SLUG}/roadmap?backlog=1"
    html = client.get(f"/p/{SLUG}/roadmap").text
    assert [p for p in re.findall(r'data-group="([^"]+)"', html)] == ["beta", "alpha"]


def test_first_plan_cannot_move_up(client: TestClient) -> None:
    _seed(closed_weeks=6)
    html = client.get(f"/p/{SLUG}/roadmap").text
    up_alpha = re.search(r'title="Выше: alpha"[^>]*>', html)
    down_beta = re.search(r'title="Ниже: beta"[^>]*>', html)
    assert up_alpha is not None and "disabled" in up_alpha.group(0)
    assert down_beta is not None and "disabled" in down_beta.group(0)
    # COR-033: стрелки только у очереди работ, на графике их нет.
    assert "/roadmap/plans/" not in html
    assert "rm-btn" not in html[html.index('class="tl-card"') : html.index('id="work-queue"')]


def test_plan_page_has_timeline(client: TestClient) -> None:
    """ADO-137: секции × время, только задачи этого плана."""
    _seed(closed_weeks=3)
    factory, engine = _factory()
    try:
        with transactional(factory) as s:
            plan_id = s.scalar(select(PlanModel.row_id).where(PlanModel.scope == "alpha"))
    finally:
        engine.dispose()
    html = client.get(f"/p/{SLUG}/plans/{plan_id}").text
    timeline = html[html.index('id="timeline"') : html.index("Next batch")]
    assert "A · Main" in timeline
    (section,) = _timeline(timeline)["groups"]
    assert {t["id"] for t in section["tasks"]} == {"AL-1", "AL-2", "DN-0", "DN-1", "DN-2"}
    assert "BE-1" not in timeline  # чужой план
    assert "спринт" not in timeline.lower()
    assert "Dependency graph" in html
    _assert_no_deadline_wording(timeline)


def test_cycle_is_explained_not_crashed(client: TestClient) -> None:
    _seed(closed_weeks=6)
    factory, engine = _factory()
    try:
        with transactional(factory) as s:
            rows = dict(
                s.execute(
                    select(TaskModel.task_id, TaskModel.row_id).where(
                        TaskModel.task_id.in_(["BE-1", "BE-2"])
                    )
                ).all()
            )
            s.add(
                DependencyModel(from_task_id=rows["BE-1"], to_task_id=rows["BE-2"], kind="blocks")
            )
            s.add(
                DependencyModel(from_task_id=rows["BE-2"], to_task_id=rows["BE-1"], kind="blocks")
            )
    finally:
        engine.dispose()
    page = client.get(f"/p/{SLUG}/roadmap")
    assert page.status_code == 200
    assert "Очередь не построена" in page.text
    assert "BE-1" in page.text and "BE-2" in page.text
    # Факт от очереди не зависит и остаётся на экране.
    assert [t["id"] for t in _timeline(page.text)["groups"][0]["tasks"] if t["e"]]


def test_duration_source_is_shown_per_task(client: TestClient) -> None:
    """ROAD-010: очередь в чел·ч — у задачи вес и его источник."""
    _seed(closed_weeks=6)
    plain = client.get(f"/p/{SLUG}/roadmap").text
    factory, engine = _factory()
    try:
        with transactional(factory) as s:
            task = s.scalars(select(TaskModel).where(TaskModel.task_id == "BE-1")).one()
            task.estimate_person_hours = 6.0
    finally:
        engine.dispose()
    weighted = client.get(f"/p/{SLUG}/roadmap").text

    assert "Вес, чел·ч" not in plain  # очередь в задачах — источник у всех один
    assert "6.0 · оценка" in weighted
    assert "средняя по проекту" in weighted  # остальные


def test_releases_are_points_and_a_table(client: TestClient) -> None:
    """COR-054: релиз — точка на шкале и строка таблицы со ссылкой на описание."""
    _seed(closed_weeks=2)
    assert "releases-table" not in client.get(f"/p/{SLUG}/roadmap").text
    record = ["release", "record", "-p", SLUG, "--url", "https://example.com/v1"]
    _cli([*record, "v1.0.0", "--at", "2026-01-05T10:00:00", "--ships", "DN-0", "--summary", "<b>x"])
    html = client.get(f"/p/{SLUG}/roadmap").text
    at = int(datetime(2026, 1, 5, 10, tzinfo=UTC).timestamp())
    assert _timeline(html)["releases"] == [
        {
            "v": "v1.0.0",
            "at": at,
            "day": "2026-01-05",
            "t": "<b>x",
            "u": "https://example.com/v1",
            "n": ["DN-0"],
        }
    ]
    assert 'href="https://example.com/v1"' in html
    assert "<b>x" not in html

    # Синк пишет строку мимо release_service: чужая схема в ссылку не попадает.
    for url in ("javascript:alert(1)", "http://["):
        factory, engine = _factory()
        with transactional(factory) as session:
            session.execute(update(ReleaseModel).values(url=url))
        engine.dispose()
        html = client.get(f"/p/{SLUG}/roadmap").text
        assert _timeline(html)["releases"][0]["u"] is None
        assert f'href="{url}' not in html


def test_milestones_are_on_the_scale_and_on_the_page(client: TestClient) -> None:
    """COR-040: веха — ромб с прогнозом, строка таблицы и блок «Вехи»."""
    _seed(closed_weeks=5)
    assert 'id="milestones"' not in client.get(f"/p/{SLUG}/roadmap").text
    create = ["milestone", "create", "-p", SLUG, "--horizon", "now", "--title"]
    _cli([*create, "<b>Бета", "beta", "--required", "plan_section:beta#A"])
    _cli([*create, "Пустая", "empty"])
    html = client.get(f"/p/{SLUG}/roadmap").text
    beta, empty = _timeline(html)["milestones"]
    assert (beta["t"], beta["h"], beta["d"], beta["n"]) == ("<b>Бета", "сейчас", 0, 1)
    assert (beta["ok"], beta["ids"]) == (False, ["BE-1", "BE-2"])
    assert beta["at"] is not None and beta["day"].startswith("≈ ")
    assert (empty["at"], empty["day"], empty["ok"]) == (None, None, False)
    assert 'id="milestones"' in html and 'data-milestone="beta"' in html
    assert "<b>Бета" not in html


def test_plan_line_appears_with_the_first_snapshot(client: TestClient) -> None:
    """COR-056: без снимка о плане ни слова; перестановка очереди его заводит."""
    _seed(closed_weeks=5)
    html = client.get(f"/p/{SLUG}/roadmap").text
    assert "tl-key-plan" not in html and "Сдвиг" not in html
    assert _timeline(html)["planned"] is False

    _cli(["plan", "move", "beta", "-p", SLUG, "--before", "alpha"])
    html = client.get(f"/p/{SLUG}/roadmap").text
    assert "tl-key-plan" in html and "Сдвиг" in html
    data = _timeline(html)
    assert data["planned"] is True
    beta = data["groups"][0]
    assert (beta["key"], beta["shift"], beta["planned"]) == ("beta", 0, beta["p50"])
    assert beta["tasks"][0]["b"][1] == beta["tasks"][0]["p"][1]


def test_reached_milestone_shows_its_day(client: TestClient) -> None:
    """COR-040: достигнутая веха — с датой, без прогноза."""
    _seed(closed_weeks=1)
    _cli(["plan", "create", "gamma", "-p", SLUG, "--principle", "x"])
    _cli(["plan", "section", "create", "gamma", "A", "Main", "-p", SLUG])
    factory, engine = _factory()
    with transactional(factory) as s:
        section = s.scalars(
            select(PlanSectionModel).join(PlanModel).where(PlanModel.scope == "gamma")
        ).one()
        task = s.scalars(select(TaskModel).where(TaskModel.task_id == "DN-0")).one()
        task.plan_id, task.section_id = section.plan_id, section.row_id
        task.completed_at = datetime(2026, 1, 5, 10, tzinfo=UTC)
    engine.dispose()
    create = ["milestone", "create", "g", "-p", SLUG, "--horizon", "now", "--title", "Готово"]
    _cli([*create, "--required", "plan_section:gamma#A"])
    html = client.get(f"/p/{SLUG}/roadmap").text
    (view,) = _timeline(html)["milestones"]
    assert (view["ok"], view["day"]) == (True, "2026-01-05")
    block = html[html.index('id="milestones"') : html.index('id="work-queue"')]
    assert "достигнута 2026-01-05" in block and "прогноз" not in block
