"""Проверка историй через сценарии: чтение (COR-046, RFC 43 §10).

Сценарий относится к истории, если проверяет (``verifies``) её саму или её критерий.
Списанные (``retired``) не в счёт. Последний результат — последняя отметка
``passed``/``failed`` в любом прогоне: ``not_checked`` о поведении ничего не говорит и
прежний результат не отменяет. Результат, полученный на другом тексте сценария, —
``outdated``: он виден, но пройденным сценарий не делает.

История проверена, когда у каждого действующего критерия есть сценарий и каждый
сценарий подтверждён и пройден на нынешнем тексте. Это не вердикт RFC 24 §9:
``scenario_assessment`` и состояние истории модуль не трогает.

Число запросов не зависит от числа историй и сценариев.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final, NamedTuple, TypedDict

from sqlalchemy import select

from cod_doc.domain.entities import ScenarioRunVerdict, ScenarioStatus, UserStoryStatus
from cod_doc.domain.relations import RefKind
from cod_doc.infra import ordering
from cod_doc.infra.models import (
    ScenarioModel,
    ScenarioRunModel,
    ScenarioRunResultModel,
    ScenarioStepModel,
    StoryAcceptanceModel,
    StorySectionModel,
    UserStoryModel,
)
from cod_doc.services import relation_service, scenario_service

if TYPE_CHECKING:
    from collections.abc import Iterable
    from datetime import datetime

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

#: Черновик ещё пишется, отложенная не делается — проверять нечего.
_NOT_VERIFIABLE: Final = (UserStoryStatus.DRAFT.value, UserStoryStatus.DEFERRED.value)

_ACCEPTED: Final = (UserStoryStatus.ACCEPTED.value, UserStoryStatus.DELIVERED.value)


class StoryNotFoundError(LookupError):
    """Истории нет в проекте."""


class ScenarioTextPayload(TypedDict):
    """Разбор строки ``scenario_service.text_of``."""

    title: str
    preconditions: str
    steps: list[str]
    expected: str


class RunResultPayload(TypedDict):
    scenario_id: str
    verdict: ScenarioRunVerdict
    seen: str | None
    by: str
    at: str
    app_version: str
    run: str
    outdated: bool
    checked_text: ScenarioTextPayload | None


class RunPayload(TypedDict):
    run: str
    started_by: str
    app_version: str
    started_at: str
    finished_at: str | None
    results: list[RunResultPayload]


class VerificationSummaryPayload(TypedDict):
    story_id: str
    status: str
    module: str | None
    verified: bool
    scenarios: int
    confirmed: int
    passed: int
    failed: int
    outdated: int
    unchecked: int
    criteria_without_scenario: list[int]


class ConfirmationPayload(TypedDict):
    confirmed: bool
    confirmed_by: str | None
    confirmed_at: str | None
    previous_text: ScenarioTextPayload | None


class ScenarioCardPayload(TypedDict):
    confirmation: ConfirmationPayload | None
    last_result: RunResultPayload | None


class VerifiedScenarioPayload(TypedDict):
    scenario_id: str
    title: str
    kind: str
    status: str
    criteria: list[int]
    confirmed: bool
    confirmed_by: str | None
    confirmed_at: str | None
    previous_text: ScenarioTextPayload | None
    last_result: RunResultPayload | None


class VerificationPayload(TypedDict):
    story_id: str
    status: str
    module: str | None
    verified: bool
    scenarios: list[VerifiedScenarioPayload]
    confirmed: int
    passed: int
    failed: int
    outdated: int
    unchecked: int
    criteria_without_scenario: list[int]
    runs: list[RunPayload]


class Blocker(NamedTuple):
    scenario_id: str
    why: list[str]


def stored_text(raw: str) -> ScenarioTextPayload:
    """Текст, записанный ``scenario_service.text_of``."""
    text: ScenarioTextPayload = json.loads(raw)
    return text


@dataclass(frozen=True, slots=True)
class RunResult:
    scenario_id: str
    verdict: ScenarioRunVerdict
    seen: str | None
    checked_text: str
    recorded_at: datetime
    by: str
    app_version: str
    run_uid: str
    outdated: bool  # текст сценария с тех пор изменился


@dataclass(frozen=True, slots=True)
class Run:
    uid: str
    started_by: str
    app_version: str
    started_at: datetime
    finished_at: datetime | None
    results: list[RunResult]


@dataclass(frozen=True, slots=True)
class ScenarioCheck:
    scenario_id: str
    title: str
    kind: str
    status: str
    confirmed: bool
    confirmed_by: str | None
    confirmed_at: datetime | None
    confirmed_text: str | None
    text: str
    criteria: list[int]  # позиции критериев; пусто — сценарий на истории целиком
    last_result: RunResult | None


@dataclass(frozen=True, slots=True)
class StoryVerification:
    story_id: str
    status: str
    module: str | None
    scenarios: list[ScenarioCheck] = field(default_factory=list)
    criteria_without_scenario: list[int] = field(default_factory=list)

    @property
    def confirmed(self) -> int:
        return sum(s.confirmed for s in self.scenarios)

    @property
    def outdated(self) -> int:
        return sum(s.last_result is not None and s.last_result.outdated for s in self.scenarios)

    @property
    def unchecked(self) -> int:
        return sum(s.last_result is None for s in self.scenarios)

    @property
    def passed(self) -> int:
        return self._current(ScenarioRunVerdict.PASSED)

    @property
    def failed(self) -> int:
        return self._current(ScenarioRunVerdict.FAILED)

    @property
    def verified(self) -> bool:
        total = len(self.scenarios)
        return (
            total > 0
            and not self.criteria_without_scenario
            and self.confirmed == total
            and self.passed == total
        )

    def blockers(self) -> list[Blocker]:
        """Что не даёт принять историю: сценарий и причины по-русски (COR-047).

        Критерий без сценария сюда не входит: его показывают, но приёмку он не держит.
        """
        found = []
        for s in self.scenarios:
            why = [] if s.confirmed else ["текст не подтверждён"]
            last = s.last_result
            if last is None:
                why.append("не проверен")
            elif last.outdated:
                why.append("проверен на прежнем тексте")
            elif last.verdict is ScenarioRunVerdict.FAILED:
                why.append("не работает")
            if why:
                found.append(Blocker(s.scenario_id, why))
        return found

    def _current(self, verdict: ScenarioRunVerdict) -> int:
        last = (s.last_result for s in self.scenarios)
        return sum(r is not None and not r.outdated and r.verdict is verdict for r in last)


# --- чтение пачкой ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Scenario:
    model: ScenarioModel
    text: str


def _live_scenarios(session: Session, project_id: ProjectId) -> dict[str, _Scenario]:
    models = session.scalars(
        select(ScenarioModel).where(
            ScenarioModel.project_id == project_id,
            ScenarioModel.status != ScenarioStatus.RETIRED.value,
        )
    ).all()
    steps: dict[int, list[str]] = defaultdict(list)
    for row_id, text in session.execute(
        select(ScenarioStepModel.scenario_row_id, ScenarioStepModel.text)
        .join(ScenarioModel, ScenarioModel.row_id == ScenarioStepModel.scenario_row_id)
        .where(ScenarioModel.project_id == project_id)
        .order_by(*ordering.order_by(ScenarioStepModel))
    ):
        steps[row_id].append(text)
    return {
        m.scenario_id: _Scenario(m, scenario_service.text_of(m, steps[m.row_id])) for m in models
    }


def _targets(session: Session, project_id: ProjectId) -> dict[str, dict[str, set[int]]]:
    """``story_id`` → ``scenario_id`` → позиции критериев (пусто — вся история)."""
    out: dict[str, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
    for source, target in relation_service.edges(
        session,
        project_id=project_id,
        type_name="verifies",
        from_kind=RefKind.SCENARIO,
        to_kinds=frozenset({RefKind.STORY, RefKind.CRITERION}),
    ):
        story_id, _, position = target.key.partition("#")
        criteria = out[story_id][source.key]
        if position.isdigit():
            criteria.add(int(position))
    return out


def _result(
    row: ScenarioRunResultModel, run: ScenarioRunModel, scenario_id: str, text: str | None
) -> RunResult:
    return RunResult(
        scenario_id=scenario_id,
        verdict=ScenarioRunVerdict(row.verdict),
        seen=row.seen,
        checked_text=row.checked_text,
        recorded_at=row.recorded_at,
        by=run.started_by,
        app_version=run.app_version,
        run_uid=run.uid or "",
        outdated=text is not None and row.checked_text != text,
    )


def _last_results(
    session: Session, project_id: ProjectId, live: dict[str, _Scenario]
) -> dict[str, RunResult]:
    rows = session.execute(
        select(ScenarioRunResultModel, ScenarioRunModel, ScenarioModel.scenario_id)
        .join(ScenarioRunModel, ScenarioRunModel.row_id == ScenarioRunResultModel.run_id)
        .join(ScenarioModel, ScenarioModel.row_id == ScenarioRunResultModel.scenario_row_id)
        .where(
            ScenarioRunModel.project_id == project_id,
            ScenarioRunResultModel.verdict != ScenarioRunVerdict.NOT_CHECKED.value,
        )
        .order_by(ScenarioRunResultModel.recorded_at, ScenarioRunResultModel.row_id)
    )
    return {
        sid: _result(row, run, sid, live[sid].text) for row, run, sid in rows if sid in live
    }  # позже записанный перекрывает


def _verifications(
    session: Session, project_id: ProjectId, stories: Iterable[tuple[UserStoryModel, str | None]]
) -> list[StoryVerification]:
    live = _live_scenarios(session, project_id)
    targets = _targets(session, project_id)
    last = _last_results(session, project_id, live)
    criteria: dict[int, list[int]] = defaultdict(list)
    for story_row_id, position in session.execute(
        select(StoryAcceptanceModel.story_id, StoryAcceptanceModel.position)
        .join(UserStoryModel, UserStoryModel.row_id == StoryAcceptanceModel.story_id)
        .where(
            UserStoryModel.project_id == project_id,
            StoryAcceptanceModel.superseded_by.is_(None),
        )
        .order_by(*ordering.order_by(StoryAcceptanceModel))
    ):
        criteria[story_row_id].append(position)

    out = []
    for story, module in stories:
        own = {sid: at for sid, at in targets.get(story.story_id, {}).items() if sid in live}
        covered = {position for at in own.values() for position in at}
        out.append(
            StoryVerification(
                story_id=story.story_id,
                status=story.status,
                module=module,
                scenarios=[
                    _check(live[sid], sorted(own[sid]), last.get(sid)) for sid in sorted(own)
                ],
                criteria_without_scenario=[p for p in criteria[story.row_id] if p not in covered],
            )
        )
    return out


def _check(scenario: _Scenario, criteria: list[int], last: RunResult | None) -> ScenarioCheck:
    m = scenario.model
    return ScenarioCheck(
        scenario_id=m.scenario_id,
        title=m.title,
        kind=m.kind,
        status=m.status,
        confirmed=scenario_service.is_confirmed(m, scenario.text),
        confirmed_by=m.confirmed_by,
        confirmed_at=m.confirmed_at,
        confirmed_text=m.confirmed_text,
        text=scenario.text,
        criteria=criteria,
        last_result=last,
    )


# --- публичное чтение ---------------------------------------------------------


def _story(session: Session, project_id: ProjectId, story_id: str) -> UserStoryModel:
    story = session.scalar(
        select(UserStoryModel).where(
            UserStoryModel.project_id == project_id, UserStoryModel.story_id == story_id
        )
    )
    if story is None:
        raise StoryNotFoundError(f"история не найдена: {story_id!r}")
    return story


def get(session: Session, *, project_id: ProjectId, story_id: str) -> StoryVerification:
    """Сводка по одной истории, в любом состоянии."""
    story = _story(session, project_id, story_id)
    section = session.get(StorySectionModel, story.section_id) if story.section_id else None
    return _verifications(session, project_id, [(story, section.key if section else None)])[0]


def _verifiable(session: Session, project_id: ProjectId) -> list[StoryVerification]:
    """Сводки по историям в порядке модулей, без модуля последними."""
    rows = session.execute(
        select(UserStoryModel, StorySectionModel.key, StorySectionModel.rank)
        .outerjoin(StorySectionModel, StorySectionModel.row_id == UserStoryModel.section_id)
        .where(
            UserStoryModel.project_id == project_id,
            UserStoryModel.status.not_in(_NOT_VERIFIABLE),
        )
    ).all()
    ordered = sorted(rows, key=lambda r: (r[1] is None, r[2] or "", r[1] or "", r[0].story_id))
    stories = [(story, key) for story, key, _ in ordered]
    return _verifications(session, project_id, stories)


def unverified(session: Session, *, project_id: ProjectId) -> list[StoryVerification]:
    """Истории, которые ещё не проверены."""
    return [v for v in _verifiable(session, project_id) if not v.verified]


def undecided(session: Session, *, project_id: ProjectId) -> list[StoryVerification]:
    """Непроверенные и те, что проверены, но ещё не приняты: решение по ним за человеком."""
    return [
        v for v in _verifiable(session, project_id) if not v.verified or v.status not in _ACCEPTED
    ]


def scenario(session: Session, *, project_id: ProjectId, scenario_id: str) -> ScenarioCheck | None:
    """Подтверждение и последний результат одного сценария; ``None`` — нет или списан."""
    live = _live_scenarios(session, project_id)
    if scenario_id not in live:
        return None
    return _check(live[scenario_id], [], _last_results(session, project_id, live).get(scenario_id))


def runs(session: Session, *, project_id: ProjectId, story_id: str) -> list[Run]:
    """Все прогоны истории, новые первыми, с результатами."""
    story = _story(session, project_id, story_id)
    live = _live_scenarios(session, project_id)
    models = session.scalars(
        select(ScenarioRunModel)
        .where(ScenarioRunModel.story_row_id == story.row_id)
        .order_by(ScenarioRunModel.started_at.desc(), ScenarioRunModel.row_id.desc())
    ).all()
    results: dict[int, list[tuple[ScenarioRunResultModel, str]]] = defaultdict(list)
    for row, sid in session.execute(
        select(ScenarioRunResultModel, ScenarioModel.scenario_id)
        .join(ScenarioRunModel, ScenarioRunModel.row_id == ScenarioRunResultModel.run_id)
        .join(ScenarioModel, ScenarioModel.row_id == ScenarioRunResultModel.scenario_row_id)
        .where(ScenarioRunModel.story_row_id == story.row_id)
        .order_by(ScenarioModel.scenario_id)
    ):
        results[row.run_id].append((row, sid))
    return [
        Run(
            uid=m.uid or "",
            started_by=m.started_by,
            app_version=m.app_version,
            started_at=m.started_at,
            finished_at=m.finished_at,
            results=[
                _result(row, m, sid, live[sid].text if sid in live else None)
                for row, sid in results[m.row_id]
            ],
        )
        for m in models
    ]


# --- вид для MCP и CLI --------------------------------------------------------


def result_to_dict(result: RunResult) -> RunResultPayload:
    """``checked_text`` — только у результата с прежнего текста: иначе он равен нынешнему."""
    return {
        "scenario_id": result.scenario_id,
        "verdict": result.verdict,
        "seen": result.seen,
        "by": result.by,
        "at": result.recorded_at.isoformat(),
        "app_version": result.app_version,
        "run": result.run_uid,
        "outdated": result.outdated,
        "checked_text": stored_text(result.checked_text) if result.outdated else None,
    }


def run_to_dict(run: Run) -> RunPayload:
    return {
        "run": run.uid,
        "started_by": run.started_by,
        "app_version": run.app_version,
        "started_at": run.started_at.isoformat(),
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "results": [result_to_dict(r) for r in run.results],
    }


def summary_to_dict(v: StoryVerification) -> VerificationSummaryPayload:
    """Одна строка списка: счётчики без самих сценариев."""
    return {
        "story_id": v.story_id,
        "status": v.status,
        "module": v.module,
        "verified": v.verified,
        "scenarios": len(v.scenarios),
        "confirmed": v.confirmed,
        "passed": v.passed,
        "failed": v.failed,
        "outdated": v.outdated,
        "unchecked": v.unchecked,
        "criteria_without_scenario": v.criteria_without_scenario,
    }


def confirmation_to_dict(check: ScenarioCheck) -> ConfirmationPayload:
    """Подтверждение сценария; ``previous_text`` — подтверждённый текст, если он уже другой."""
    changed = check.confirmed_text is not None and check.confirmed_text != check.text
    return {
        "confirmed": check.confirmed,
        "confirmed_by": check.confirmed_by,
        "confirmed_at": check.confirmed_at.isoformat() if check.confirmed_at else None,
        "previous_text": stored_text(check.confirmed_text)
        if changed and check.confirmed_text
        else None,
    }


def scenario_to_dict(check: ScenarioCheck | None) -> ScenarioCardPayload:
    """Поля карточки одного сценария; у списанного оба пусты."""
    last = check.last_result if check else None
    return {
        "confirmation": confirmation_to_dict(check) if check else None,
        "last_result": result_to_dict(last) if last else None,
    }


def verification_to_dict(v: StoryVerification, runs: list[Run]) -> VerificationPayload:
    return {
        "story_id": v.story_id,
        "status": v.status,
        "module": v.module,
        "verified": v.verified,
        "scenarios": [
            {
                "scenario_id": s.scenario_id,
                "title": s.title,
                "kind": s.kind,
                "status": s.status,
                "criteria": s.criteria,
                **confirmation_to_dict(s),
                "last_result": result_to_dict(s.last_result) if s.last_result else None,
            }
            for s in v.scenarios
        ],
        "confirmed": v.confirmed,
        "passed": v.passed,
        "failed": v.failed,
        "outdated": v.outdated,
        "unchecked": v.unchecked,
        "criteria_without_scenario": v.criteria_without_scenario,
        "runs": [run_to_dict(r) for r in runs],
    }
