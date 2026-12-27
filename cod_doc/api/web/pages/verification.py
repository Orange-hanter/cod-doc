"""Проверка историй по сценариям (COR-047, RFC 43 §10; макет — ``design/story-verification``).

- ``GET  /p/{slug}/verification``                         — истории к проверке по модулям;
- ``GET  /p/{slug}/verification/{story_id}``              — проход: ``?at=`` — шаг;
- ``POST /p/{slug}/verification/{story_id}/start``        — начать прогон на версии;
- ``POST …/{story_id}/scenarios/{scenario_id}/{action}``  — отметка, текст, баг;
- ``POST …/{story_id}/decision``                          — принять или вернуть.

Состояния на клиенте нет: шаг — в адресе, отметки — в прогоне. Без ``at`` страница
открывает первый сценарий без отметки, поэтому прерванный проход продолжается с того же
места. Правила — в сервисах, здесь только показ и разбор форм.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Annotated, Final, TypedDict
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from cod_doc.api.deps import ProjectDb, get_project
from cod_doc.api.web._author import web_author
from cod_doc.api.web.assist_ui import SCREEN_VERIFICATION, assist_target
from cod_doc.api.web.errors import ConflictWebError, NotFoundWebError
from cod_doc.api.web.scenario_text import scenario_html
from cod_doc.api.web.templates_env import templates
from cod_doc.config import Config
from cod_doc.domain.entities import ScenarioKind, ScenarioRunVerdict, UserStoryStatus
from cod_doc.domain.ids import ProjectId
from cod_doc.services import (
    release_tags,
    scenario_run_service,
    scenario_service,
    story_decision_service,
    story_service,
    story_verification_service,
)
from cod_doc.services.story_status_machine import STATUS_LABELS
from cod_doc.services.story_verification_service import ScenarioTextPayload

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cod_doc.domain.entities import StoryAcceptance, Task, UserStory
    from cod_doc.services.story_verification_service import (
        Run,
        RunResult,
        ScenarioCheck,
        StoryVerification,
    )

router = APIRouter()


_PASSED, _FAILED = ScenarioRunVerdict.PASSED.value, ScenarioRunVerdict.FAILED.value
#: Отметка → (подпись, тон метки).
VERDICTS: Final[dict[str, tuple[str, str]]] = {
    _PASSED: ("работает", "ok"),
    _FAILED: ("не работает", "signal"),
    ScenarioRunVerdict.NOT_CHECKED.value: ("не проверялось", "neutral"),
    "outdated": ("проверен на прежнем тексте", "warn"),
    "": ("не проверен", "neutral"),
}
KIND_LABELS: Final[dict[str, str]] = {
    ScenarioKind.HAPPY_PATH.value: "основной ход",
    ScenarioKind.ERROR_PATH.value: "ошибка",
    ScenarioKind.BOUNDARY_VALUE.value: "граничное значение",
    ScenarioKind.INVARIANT.value: "инвариант",
    ScenarioKind.INTEGRATION.value: "связка частей",
}
_ACCEPTED: Final = (UserStoryStatus.ACCEPTED.value, UserStoryStatus.DELIVERED.value)
#: Раскрытая под кнопками форма; на каждом шаге — не больше одной.
_PANELS: Final = frozenset({"failed", "edit", "reject", "return"})
_START, _END, _DONE = "start", "end", "done"
#: Тегов в списке версий; более старую вводят руками.
_TAGS_SHOWN: Final = 15
FILTERS: Final[tuple[tuple[str, str], ...]] = (
    ("all", "Все"),
    ("ready", "Можно проверить"),
    ("failed", "Не работает"),
    ("empty", "Без сценариев"),
)


def _url(slug: str, story_id: str = "", **query: str) -> str:
    path = f"/p/{slug}/verification" + (f"/{story_id}" if story_id else "")
    return f"{path}?{urlencode(query)}" if query else path


@contextmanager
def _refusals(session: Session) -> Iterator[None]:
    """Отказ сервиса — сообщение на той же странице; записанное до отказа откатывается."""
    try:
        yield
    except story_verification_service.StoryNotFoundError as exc:
        raise NotFoundWebError(str(exc)) from exc
    except (ValueError, LookupError) as exc:
        session.rollback()
        raise ConflictWebError(str(exc)) from exc
    session.commit()


# --- список -------------------------------------------------------------------


def _checkable(v: StoryVerification) -> bool:
    """Есть что проверить или решить."""
    return bool(v.scenarios) and (bool(v.blockers()) or v.status not in _ACCEPTED)


def _matches(v: StoryVerification, show: str) -> bool:
    return {
        "ready": _checkable(v),
        "failed": v.failed > 0,
        "empty": not v.scenarios,
    }.get(show, True)


class StepView(ScenarioTextPayload):
    scenario_id: str
    kind: str
    confirmed: bool
    confirmed_by: str
    verdict: str
    verdict_label: str
    tone: str
    number: int


class RailGroup(TypedDict):
    number: int | None
    text: str
    steps: list[StepView]


def _list_row(v: StoryVerification, text: str, *, started: bool) -> dict[str, object]:
    status = UserStoryStatus(v.status)
    return {
        "story_id": v.story_id,
        "text": text,
        "status": v.status,
        "status_label": STATUS_LABELS[status],
        "scenarios": len(v.scenarios),
        "confirmed": v.confirmed,
        "passed": v.passed,
        "failed": v.failed,
        "uncovered": len(v.criteria_without_scenario),
        "started": started,
        "checkable": _checkable(v),
    }


@router.get("/p/{slug}/verification", response_class=HTMLResponse)
def verification_list(
    request: Request, slug: str, db: ProjectDb, show: str = "all"
) -> HTMLResponse:
    proj = get_project(slug)
    session, project_id = db
    found = story_verification_service.undecided(session, project_id=project_id)
    started = scenario_run_service.open_stories(
        session, project_id=project_id, author=web_author(request)
    )
    texts = {s.story_id: s.narrative for s in story_service.list_for_project(session, project_id)}
    titles = {s.key: s.title for s in story_service.list_sections(session, project_id)}
    if show not in dict(FILTERS):
        show = "all"

    groups: dict[str | None, list[StoryVerification]] = {}
    for v in found:
        if _matches(v, show):
            groups.setdefault(v.module, []).append(v)
    blocks = []
    for module, own in groups.items():
        # Начатые и доступные — первыми: хвост группы свёрнут.
        own.sort(key=lambda v: (v.story_id not in started, not _checkable(v)))
        ready = sum(_checkable(v) for v in own)
        blocks.append(
            {
                "title": titles.get(module or "", module or "Без модуля"),
                "ready": ready,
                "scenarios": sum(len(v.scenarios) for v in own),
                "rows": [
                    _list_row(v, texts[v.story_id], started=v.story_id in started) for v in own
                ],
            }
        )
    return templates.TemplateResponse(
        request,
        "project/verification_list.html",
        {
            "project": {"name": proj.entry.name},
            "blocks": blocks,
            "total": len(found),
            "ready": sum(_checkable(v) for v in found),
            "empty": sum(not v.scenarios for v in found),
            "filters": [
                {
                    "label": label,
                    "count": sum(_matches(v, key) for v in found),
                    "href": _url(proj.entry.name, **({} if key == "all" else {"show": key})),
                    "active": key == show,
                }
                for key, label in FILTERS
            ],
            "assist_target": assist_target(screen=SCREEN_VERIFICATION),
        },
    )


# --- проход -------------------------------------------------------------------


def _verdict(check: ScenarioCheck, run: Run | None) -> str:
    """Что известно о сценарии сейчас: по этому же решается приёмка."""
    last = check.last_result
    if last is not None:
        return "outdated" if last.outdated else last.verdict
    marked = run is not None and any(r.scenario_id == check.scenario_id for r in run.results)
    return ScenarioRunVerdict.NOT_CHECKED.value if marked else ""


def _marks(run: Run | None) -> dict[str, RunResult]:
    """Отметки открытого прогона; отметка на прежнем тексте — уже не отметка."""
    return {} if run is None else {r.scenario_id: r for r in run.results if not r.outdated}


def _walk_order(v: StoryVerification, positions: list[int]) -> list[ScenarioCheck]:
    """Сценарии в порядке критериев; те, что про историю целиком, — последними."""
    place = {p: i for i, p in enumerate(positions)}
    last = len(positions)
    return sorted(
        v.scenarios, key=lambda s: min((place.get(p, last) for p in s.criteria), default=last)
    )


def _step(check: ScenarioCheck, run: Run | None, number: int) -> StepView:
    text = story_verification_service.stored_text(check.text)
    verdict = _verdict(check, run)
    label, tone = VERDICTS[verdict]
    return {
        **text,
        "scenario_id": check.scenario_id,
        "kind": KIND_LABELS.get(check.kind, check.kind),
        "confirmed": check.confirmed,
        "confirmed_by": (check.confirmed_by or "").removeprefix("human:"),
        "verdict": verdict,
        "verdict_label": label,
        "tone": tone,
        "number": number,
    }


def _rail(
    steps: list[StepView], order: list[ScenarioCheck], criteria: list[StoryAcceptance]
) -> list[RailGroup]:
    """Критерии со своими сценариями; сценарии истории целиком — отдельной группой."""
    live = {c.position for c in criteria}
    pairs = list(zip(steps, order, strict=True))
    groups: list[RailGroup] = [
        {
            "number": i,
            "text": c.criterion,
            "steps": [step for step, check in pairs if c.position in check.criteria],
        }
        for i, c in enumerate(criteria, 1)
    ]
    whole = [step for step, check in pairs if live.isdisjoint(check.criteria)]
    if whole:
        groups.append({"number": None, "text": "История целиком", "steps": whole})
    return groups


def _blockers(
    v: StoryVerification, story: UserStory, tasks: list[Task], slug: str
) -> list[dict[str, str]]:
    out = []
    if not story_decision_service.may_accept(story.status):
        out.append({"ref": story.story_id, "href": "", "why": STATUS_LABELS[story.status]})
    out += [
        {"ref": t.task_id, "href": f"/p/{slug}/tasks/{t.task_id}", "why": "задача открыта"}
        for t in tasks
    ]
    out += [
        {"ref": sid, "href": _url(slug, v.story_id, at=sid), "why": ", ".join(why)}
        for sid, why in v.blockers()
    ]
    return out


def _outcome(status: UserStoryStatus) -> str:
    """Что сделает «Принять» — словами, для нынешнего состояния."""
    if status.value in _ACCEPTED:
        return "История уже принята: состояние не изменится, прогон закончится."
    if status is UserStoryStatus.IN_REVIEW:
        return "История на приёмке: она станет принятой."
    return "Открытых задач по истории нет: она перейдёт на приёмку и сразу станет принятой."


def _place(
    at: str, run: Run | None, order: list[ScenarioCheck], marks: dict[str, RunResult]
) -> str:
    """Шаг из адреса или место, где проход остановился."""
    ids = [s.scenario_id for s in order]
    if at == _DONE:
        return at
    if run is None or at == _START:
        return _START if ids else _END
    if at == _END or at in ids:
        return at
    return next((sid for sid in ids if sid not in marks), _END)


@router.get("/p/{slug}/verification/{story_id}", response_class=HTMLResponse)
def verification_show(
    request: Request, slug: str, story_id: str, db: ProjectDb, at: str = "", panel: str = ""
) -> HTMLResponse:
    proj = get_project(slug)
    name = proj.entry.name
    session, project_id = db
    author = web_author(request)
    story = story_service.get(session, story_id, project_id=project_id)
    if story is None:
        raise HTTPException(404, f"История не найдена: {story_id}")
    v = story_verification_service.get(session, project_id=project_id, story_id=story_id)
    run = scenario_run_service.current(
        session, project_id=project_id, story_id=story_id, author=author
    )
    criteria = [
        c
        for c in story_service.list_acceptance(session, story_id, project_id=project_id)
        if c.superseded_by is None
    ]
    order = _walk_order(v, [c.position for c in criteria])
    steps = [_step(check, run, i) for i, check in enumerate(order, 1)]
    marks = _marks(run)
    place = _place(at, run, order, marks)
    index = next((i for i, s in enumerate(steps) if s["scenario_id"] == place), None)
    rail = _rail(steps, order, criteria)
    module = {s.key: s.title for s in story_service.list_sections(session, project_id)}.get(
        v.module or "", ""
    )
    context: dict[str, object] = {
        "project": {"name": name},
        "base": _url(name, story_id),
        "list_href": _url(name),
        "story": {
            "story_id": story_id,
            "text": story.narrative,
            "status": story.status.value,
            "status_label": STATUS_LABELS[story.status],
            "module": module,
        },
        "run": run,
        "place": place,
        "panel": panel if panel in _PANELS else "",
        "steps": steps,
        "marked": len(marks),
        "drafts": sum(not s["confirmed"] for s in steps),
        "rail": rail,
        "assist_target": assist_target(
            "story", story_id, title=story.narrative.splitlines()[0] if story.narrative else ""
        ),
    }
    if index is not None:
        sid = steps[index]["scenario_id"]
        mark = marks.get(sid)
        last = order[index].last_result
        context |= {
            "step": steps[index],
            "html": scenario_html(
                session,
                project_id,
                proj.entry,
                preconditions=steps[index]["preconditions"],
                steps=steps[index]["steps"],
                expected=steps[index]["expected"],
            ),
            "mark_now": mark.verdict.value if mark else "",
            "seen": (mark.seen if mark else None) or "",
            # Прошлая проверка — только из другого прогона или на другом тексте.
            "last": last
            if last and (last.outdated or run is None or last.run_uid != run.uid)
            else None,
            "last_label": VERDICTS[last.verdict.value][0] if last else "",
            "bug": story_decision_service.open_bug(session, project_id=project_id, scenario_id=sid),
            "prev": steps[index - 1]["scenario_id"] if index else "",
            "next": steps[index + 1]["scenario_id"] if index + 1 < len(steps) else _END,
        }
    elif place == _START:
        context["tags"] = release_tags.version_tags(proj.entry.root, Config.project_repo_url(name))[
            :_TAGS_SHOWN
        ]
        context["version"] = scenario_run_service.last_version(session, project_id=project_id)
    elif place == _END:
        tasks = story_decision_service.open_tasks(session, project_id=project_id, story=story)
        context |= {
            "passed": v.passed,
            "blockers": _blockers(v, story, tasks, name),
            "uncovered": [g["number"] for g in rail if not g["steps"]],
            "outcome": _outcome(story.status),
            "may_send_back": story_decision_service.may_send_back(story.status),
            "reason": "\n".join(
                f"{s.scenario_id}: {s.last_result.seen}"
                for s in order
                if s.last_result and s.last_result.verdict.value == _FAILED
            ),
        }
    else:
        waiting = story_verification_service.undecided(session, project_id=project_id)
        context["accepted"] = story.status.value in _ACCEPTED
        context["next_story"] = next(
            (w.story_id for w in waiting if _checkable(w) and w.story_id != story_id), ""
        )
    return templates.TemplateResponse(request, "project/verification_show.html", context)


# --- запись -------------------------------------------------------------------


@router.post("/p/{slug}/verification/{story_id}/start")
def verification_start(
    request: Request,
    slug: str,
    story_id: str,
    db: ProjectDb,
    version: str = Form(""),
    other: str = Form(""),
) -> Response:
    """Начать прогон. Открытый прогон на другой версии заканчивается, его отметки остаются.

    ``version`` — выбор из тегов, ``other`` — версия, введённая вместо него.
    """
    version = other.strip() or version.strip()
    name = get_project(slug).entry.name
    session, project_id = db
    author = web_author(request)
    with _refusals(session):
        run = scenario_run_service.current(
            session, project_id=project_id, story_id=story_id, author=author
        )
        if run is not None and version and run.app_version != version:
            scenario_run_service.finish(
                session, project_id=project_id, story_id=story_id, author=author
            )
        scenario_run_service.start(
            session, project_id=project_id, story_id=story_id, author=author, app_version=version
        )
    return RedirectResponse(_url(name, story_id), status_code=303)


def _order_ids(session: Session, project_id: ProjectId, story_id: str) -> list[str]:
    v = story_verification_service.get(session, project_id=project_id, story_id=story_id)
    positions = [
        c.position
        for c in story_service.list_acceptance(session, story_id, project_id=project_id)
        if c.superseded_by is None
    ]
    return [s.scenario_id for s in _walk_order(v, positions)]


def _after(session: Session, project_id: ProjectId, story_id: str, scenario_id: str) -> str:
    ids = _order_ids(session, project_id, story_id)
    at = ids.index(scenario_id) + 1 if scenario_id in ids else len(ids)
    return ids[at] if at < len(ids) else _END


@router.post("/p/{slug}/verification/{story_id}/scenarios/{scenario_id}/result")
def verification_result(
    request: Request,
    slug: str,
    story_id: str,
    scenario_id: str,
    db: ProjectDb,
    verdict: Annotated[ScenarioRunVerdict, Form()],
    seen: str = Form(""),
) -> Response:
    """Отметить сценарий. Дальше — следующий; нерабочий и черновик оставляют на месте."""
    name = get_project(slug).entry.name
    session, project_id = db
    with _refusals(session):
        scenario_run_service.record(
            session,
            project_id=project_id,
            story_id=story_id,
            scenario_id=scenario_id,
            verdict=verdict,
            seen=seen,
            author=web_author(request),
        )
        check = story_verification_service.scenario(
            session, project_id=project_id, scenario_id=scenario_id
        )
        stay = verdict is ScenarioRunVerdict.FAILED or check is None or not check.confirmed
        at = scenario_id if stay else _after(session, project_id, story_id, scenario_id)
    return RedirectResponse(_url(name, story_id, at=at), status_code=303)


@router.post("/p/{slug}/verification/{story_id}/scenarios/{scenario_id}/confirm")
def verification_confirm(
    request: Request, slug: str, story_id: str, scenario_id: str, db: ProjectDb
) -> Response:
    """Подтвердить текст. Уже отмеченный сценарий на этом закончен — открыть следующий."""
    name = get_project(slug).entry.name
    session, project_id = db
    author = web_author(request)
    with _refusals(session):
        scenario_service.confirm(
            session, project_id=project_id, scenario_id=scenario_id, author=author
        )
        run = scenario_run_service.current(
            session, project_id=project_id, story_id=story_id, author=author
        )
        mark = _marks(run).get(scenario_id)
        done = mark is not None and mark.verdict is not ScenarioRunVerdict.FAILED
        at = _after(session, project_id, story_id, scenario_id) if done else scenario_id
    return RedirectResponse(_url(name, story_id, at=at), status_code=303)


@router.post("/p/{slug}/verification/{story_id}/scenarios/{scenario_id}/edit")
def verification_edit(
    request: Request,
    slug: str,
    story_id: str,
    scenario_id: str,
    db: ProjectDb,
    title: str = Form(""),
    preconditions: str = Form(""),
    steps: str = Form(""),
    expected: str = Form(""),
) -> Response:
    """Поправить текст и сразу подтвердить его: правит тот же человек, что подтверждает."""
    name = get_project(slug).entry.name
    session, project_id = db
    author = web_author(request)
    with _refusals(session):
        if not all(field.strip() for field in (title, preconditions, steps, expected)):
            raise ValueError("нужны название, предусловия, шаги и ожидаемый результат")
        scenario_service.update(
            session,
            project_id=project_id,
            scenario_id=scenario_id,
            author=author,
            title=title.strip(),
            preconditions=_text(preconditions),
            expected=_text(expected),
        )
        scenario_service.set_steps(
            session,
            project_id=project_id,
            scenario_id=scenario_id,
            steps=[line.strip() for line in steps.splitlines() if line.strip()],
            author=author,
        )
        scenario_service.confirm(
            session, project_id=project_id, scenario_id=scenario_id, author=author
        )
    return RedirectResponse(_url(name, story_id, at=scenario_id), status_code=303)


def _text(value: str) -> str:
    """Текст из ``textarea``: браузер шлёт CRLF, а сравнение с записанным — посимвольное."""
    return value.replace("\r\n", "\n").strip()


@router.post("/p/{slug}/verification/{story_id}/scenarios/{scenario_id}/reject")
def verification_reject(
    request: Request, slug: str, story_id: str, scenario_id: str, db: ProjectDb
) -> Response:
    """Отклонить черновик: сценарий списывается и из проверки уходит."""
    name = get_project(slug).entry.name
    session, project_id = db
    with _refusals(session):
        at = _after(session, project_id, story_id, scenario_id)
        scenario_service.retire(
            session,
            project_id=project_id,
            scenario_id=scenario_id,
            author=web_author(request),
            reason=f"отклонён при проверке {story_id}",
        )
    return RedirectResponse(_url(name, story_id, at=at), status_code=303)


@router.post("/p/{slug}/verification/{story_id}/scenarios/{scenario_id}/bug")
def verification_bug(
    request: Request, slug: str, story_id: str, scenario_id: str, db: ProjectDb
) -> Response:
    name = get_project(slug).entry.name
    session, project_id = db
    with _refusals(session):
        story_decision_service.report_bug(
            session,
            project_id=project_id,
            story_id=story_id,
            scenario_id=scenario_id,
            author=web_author(request),
        )
    return RedirectResponse(_url(name, story_id, at=scenario_id), status_code=303)


@router.post("/p/{slug}/verification/{story_id}/decision")
def verification_decision(
    request: Request,
    slug: str,
    story_id: str,
    db: ProjectDb,
    decision: str = Form(...),
    reason: str = Form(""),
) -> Response:
    name = get_project(slug).entry.name
    session, project_id = db
    author = web_author(request)
    with _refusals(session):
        if decision == "accept":
            story_decision_service.accept(
                session, project_id=project_id, story_id=story_id, author=author
            )
        elif decision == "return":
            story_decision_service.send_back(
                session,
                project_id=project_id,
                story_id=story_id,
                author=author,
                reason=_text(reason),
            )
        else:
            raise ValueError(f"неизвестное решение: {decision!r}")
    return RedirectResponse(_url(name, story_id, at=_DONE), status_code=303)
