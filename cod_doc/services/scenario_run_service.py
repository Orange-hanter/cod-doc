"""Прогон сценариев истории человеком: запись (COR-046, RFC 43 §10).

Прогон принадлежит тому, кто его начал: у человека на историю — не больше одного
открытого, поэтому прерванный проход продолжается с того же места. Пока прогон открыт,
отметку по сценарию можно исправить; законченный не меняется, повторная проверка — новый
прогон. Вместе с отметкой хранится текст сценария, который проверяли.

Пишет только ``human:<имя>``. ``scenario_assessment``, состояние истории и её критериев
прогон не меняет. Ревизий у прогона нет, след — событие ``scenario.run_*`` с прежней
отметкой в payload.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.domain.entities import ScenarioRunVerdict
from cod_doc.infra.models import (
    ScenarioModel,
    ScenarioRunModel,
    ScenarioRunResultModel,
    UserStoryModel,
)
from cod_doc.services import activity_service, scenario_service, story_verification_service
from cod_doc.services.human_decision import require_human

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.story_verification_service import Run


class ScenarioRunError(ValueError):
    """Прогон или отметку нельзя записать."""


def _story(session: Session, project_id: ProjectId, story_id: str) -> UserStoryModel:
    story = session.scalar(
        select(UserStoryModel).where(
            UserStoryModel.project_id == project_id, UserStoryModel.story_id == story_id
        )
    )
    if story is None:
        raise story_verification_service.StoryNotFoundError(f"история не найдена: {story_id!r}")
    return story


def _open_run(session: Session, story: UserStoryModel, author: str) -> ScenarioRunModel | None:
    return session.scalars(
        select(ScenarioRunModel)
        .where(
            ScenarioRunModel.story_row_id == story.row_id,
            ScenarioRunModel.started_by == author,
            ScenarioRunModel.finished_at.is_(None),
        )
        .order_by(ScenarioRunModel.started_at.desc(), ScenarioRunModel.row_id.desc())
        .limit(1)
    ).first()


def _require_open(session: Session, story: UserStoryModel, author: str) -> ScenarioRunModel:
    run = _open_run(session, story, author)
    if run is None:
        raise ScenarioRunError(
            f"у {author} нет открытого прогона {story.story_id}: сначала начните его"
        )
    return run


def _view(session: Session, project_id: ProjectId, story_id: str, run: ScenarioRunModel) -> Run:
    runs = story_verification_service.runs(session, project_id=project_id, story_id=story_id)
    return next(r for r in runs if r.uid == run.uid)


def current(session: Session, *, project_id: ProjectId, story_id: str, author: str) -> Run | None:
    """Открытый прогон этого человека по истории — с него продолжается проверка."""
    run = _open_run(session, _story(session, project_id, story_id), author)
    return None if run is None else _view(session, project_id, story_id, run)


def open_stories(session: Session, *, project_id: ProjectId, author: str) -> set[str]:
    """Истории, проверку которых этот человек начал и не закончил."""
    return set(
        session.scalars(
            select(UserStoryModel.story_id)
            .join(ScenarioRunModel, ScenarioRunModel.story_row_id == UserStoryModel.row_id)
            .where(
                ScenarioRunModel.project_id == project_id,
                ScenarioRunModel.started_by == author,
                ScenarioRunModel.finished_at.is_(None),
            )
        )
    )


def last_version(session: Session, *, project_id: ProjectId) -> str:
    """Версия приложения из последнего прогона проекта; прогонов нет — пустая строка."""
    return (
        session.scalar(
            select(ScenarioRunModel.app_version)
            .where(ScenarioRunModel.project_id == project_id)
            .order_by(ScenarioRunModel.started_at.desc(), ScenarioRunModel.row_id.desc())
            .limit(1)
        )
        or ""
    )


def start(
    session: Session, *, project_id: ProjectId, story_id: str, author: str, app_version: str
) -> Run:
    """Начать прогон; открытый прогон этого человека на той же версии продолжается."""
    require_human(author, "проверить историю")
    version = app_version.strip()
    if not version:
        raise ScenarioRunError("нужна версия приложения, которую проверяют (app_version)")
    story = _story(session, project_id, story_id)
    run = _open_run(session, story, author)
    if run is None:
        run = ScenarioRunModel(
            project_id=project_id,
            story_row_id=story.row_id,
            started_by=author,
            app_version=version,
            started_at=datetime.now(UTC),
        )
        session.add(run)
        session.flush()
        activity_service.emit_for_write(
            session,
            project_id,
            "scenario.run_started",
            author,
            scope_kind="story",
            scope_id=story_id,
            payload={"run_uid": run.uid, "app_version": version},
            summary=f"Story {story_id}: scenario run started on {version}",
        )
    elif run.app_version != version:
        raise ScenarioRunError(
            f"открыт прогон {story_id} на версии {run.app_version!r}: закончите его, "
            f"потом начинайте на {version!r}"
        )
    return _view(session, project_id, story_id, run)


def record(
    session: Session,
    *,
    project_id: ProjectId,
    story_id: str,
    scenario_id: str,
    verdict: ScenarioRunVerdict,
    author: str,
    seen: str | None = None,
) -> Run:
    """Отметить сценарий в открытом прогоне; повторная отметка заменяет прежнюю."""
    require_human(author, "записать результат проверки")
    saw = (seen or "").strip() or None
    if verdict is ScenarioRunVerdict.FAILED and saw is None:
        raise ScenarioRunError("для failed («не работает») опишите, что увидели (seen)")
    story = _story(session, project_id, story_id)
    run = _require_open(session, story, author)
    own = {
        s.scenario_id
        for s in story_verification_service.get(
            session, project_id=project_id, story_id=story_id
        ).scenarios
    }
    if scenario_id not in own:
        raise ScenarioRunError(
            f"{scenario_id} не проверяет {story_id}; её сценарии: {', '.join(sorted(own)) or 'нет'}"
        )
    scenario = session.scalars(
        select(ScenarioModel).where(
            ScenarioModel.project_id == project_id, ScenarioModel.scenario_id == scenario_id
        )
    ).one()
    row = session.scalar(
        select(ScenarioRunResultModel).where(
            ScenarioRunResultModel.run_id == run.row_id,
            ScenarioRunResultModel.scenario_row_id == scenario.row_id,
        )
    )
    previous = None if row is None else {"verdict": row.verdict, "seen": row.seen}
    if row is None:
        row = ScenarioRunResultModel(run_id=run.row_id, scenario_row_id=scenario.row_id)
        session.add(row)
    row.verdict = verdict.value
    row.seen = saw
    row.checked_text = scenario_service.current_text(session, scenario)
    row.recorded_at = datetime.now(UTC)
    session.flush()
    activity_service.emit_for_write(
        session,
        project_id,
        "scenario.run_recorded",
        author,
        scope_kind="scenario",
        scope_id=scenario_id,
        payload={
            "run_uid": run.uid,
            "story_id": story_id,
            "verdict": verdict.value,
            "seen": saw,
            "previous": previous,
        },
        summary=f"Scenario {scenario_id}: {verdict.value} in a run of {story_id}",
    )
    return _view(session, project_id, story_id, run)


def finish(session: Session, *, project_id: ProjectId, story_id: str, author: str) -> Run:
    """Закончить свой открытый прогон. Сценарии без отметки остаются непроверенными."""
    require_human(author, "закончить прогон")
    story = _story(session, project_id, story_id)
    run = _require_open(session, story, author)
    run.finished_at = datetime.now(UTC)
    session.flush()
    view = _view(session, project_id, story_id, run)
    activity_service.emit_for_write(
        session,
        project_id,
        "scenario.run_finished",
        author,
        scope_kind="story",
        scope_id=story_id,
        payload={"run_uid": run.uid, "results": len(view.results)},
        summary=f"Story {story_id}: scenario run finished, {len(view.results)} result(s)",
    )
    return view
