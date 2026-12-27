"""Дорожная карта проекта — ``/p/{slug}/roadmap`` (RFC 36 §3.5, ROAD-007/008).

Порядок работ всего проекта и прогноз «когда очередь дойдёт» по недельной
пропускной способности. Даты — не сроки: подпись шкалы и легенда говорят это
прямо (контракт C-19). Порядок меняют в единой очереди работ под таймлайном
(``queue_service``, COR-033), формы без JS.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from cod_doc.api.deps import ProjectDb, get_project
from cod_doc.api.web.assist_ui import SCREEN_ROADMAP, assist_target
from cod_doc.api.web.errors import NotFoundWebError, ValidationWebError
from cod_doc.api.web.fragments._shared import _is_htmx
from cod_doc.api.web.templates_env import templates
from cod_doc.api.web.timeline_view import HORIZON_LABELS, plan_groups
from cod_doc.domain.ids import ProjectId
from cod_doc.domain.roadmap import FORECAST_WINDOW_WEEKS
from cod_doc.services import plan_service, queue_service, roadmap_service, timeline_service
from cod_doc.services.plan_service import PlanNotFoundError
from cod_doc.services.serializers import roadmap_to_dict
from cod_doc.services.story_status_machine import STATUS_LABELS

router = APIRouter()


_WARNINGS = {
    "inflow_exceeds": "За окно создано больше задач, чем закрыто: даты оптимистичны.",
    "short_sample": "Истории меньше 4 недель: показан только порядок, без дат.",
    "zero_sample": "За окно не закрыто ни одной задачи: показан только порядок, без дат.",
    "beyond_horizon": "Хвост очереди дальше 26 недель: эти задачи без дат.",
}


def _context(
    session: Session,
    project_id: ProjectId,
    slug: str,
    *,
    backlog: bool,
) -> dict[str, object]:
    plan_ids = {p.scope: p.row_id for p in plan_service.list_for_project(session, project_id)}
    queue = {
        "work_queue": queue_service.items(session, project_id=project_id),
        "hints": queue_service.transfer_hints(session, project_id=project_id),
        "plan_ids": plan_ids,
        "story_labels": STATUS_LABELS,
    }
    now = datetime.now(UTC)
    try:
        built = roadmap_service.build(
            session, project_id=project_id, asof=now.date(), include_backlog=backlog
        )
        cycle, payload = None, roadmap_to_dict(built)
    except roadmap_service.RoadmapCycleError as exc:
        built, cycle, payload = None, str(exc), None
    timeline = timeline_service.build(
        session,
        project_id=project_id,
        now=now,
        with_tasks=True,
        include_backlog=backlog,
        roadmap=built,
    )
    return {
        **queue,
        "asof": now.date(),
        "cycle": cycle,
        "timeline": plan_groups(
            timeline,
            slug=slug,
            plan_href=lambda scope: f"/p/{slug}/plans/{plan_ids[scope]}",
        ),
        "milestones": timeline["milestones"],
        "horizon_labels": HORIZON_LABELS,
        "payload": payload,
        "warnings": [_WARNINGS.get(w, w) for w in timeline["warnings"]],
    }


@router.get("/p/{slug}/roadmap", response_class=HTMLResponse)
def roadmap_page(
    request: Request,
    slug: str,
    db: ProjectDb,
    backlog: bool = False,
) -> HTMLResponse:
    """Таймлайн планов (факт и прогноз), очередь работ и порядок задач."""
    proj = get_project(slug)
    session, project_id = db
    context = _context(session, project_id, proj.entry.name, backlog=backlog)
    return templates.TemplateResponse(
        request,
        "project/roadmap.html",
        {
            "assist_target": assist_target(screen=SCREEN_ROADMAP),
            "project": {"name": proj.entry.name},
            "weeks": FORECAST_WINDOW_WEEKS,
            "backlog": backlog,
            **context,
        },
    )


@router.post("/p/{slug}/roadmap/plans/{scope}/move", response_class=HTMLResponse)
def roadmap_move_plan(
    request: Request,
    slug: str,
    scope: str,
    db: ProjectDb,
    direction: Annotated[Literal["up", "down"], Form()],
    backlog: Annotated[bool, Form()] = False,
) -> Response:
    """Переставить план на одну строку дорожной карты выше/ниже (ROAD-008).

    Соседи — планы, видимые на дорожной карте (с открытыми задачами); план
    встаёт перед верхним соседом или после нижнего — ``plan_service.move_plan``,
    ревизия и событие ``plan.moved`` от ``human:web``. Страницы этот роут больше
    не зовут: кнопки — у очереди работ (COR-033).
    """
    proj = get_project(slug)
    session, project_id = db
    try:
        visible = [
            bar.scope
            for bar in roadmap_service.sequence(
                session, project_id=project_id, include_backlog=backlog
            ).plans
        ]
    except roadmap_service.RoadmapCycleError as exc:
        raise ValidationWebError(str(exc)) from exc
    if scope not in visible:
        raise NotFoundWebError(f"План {scope} не на дорожной карте")
    i = visible.index(scope)
    neighbour = i - 1 if direction == "up" else i + 1
    if 0 <= neighbour < len(visible):
        where = {"before" if direction == "up" else "after": visible[neighbour]}
        try:
            plan_service.move_plan(
                session,
                project_id=project_id,
                plan_scope=scope,
                author="human:web",
                reason="web roadmap reorder",
                **where,
            )
            session.commit()
        except (PlanNotFoundError, ValueError) as exc:
            session.rollback()
            raise ValidationWebError(str(exc)) from exc

    if _is_htmx(request):
        context = _context(session, project_id, proj.entry.name, backlog=backlog)
        return templates.TemplateResponse(
            request,
            "_frag/roadmap_body.html",
            {
                "project": {"name": proj.entry.name},
                "weeks": FORECAST_WINDOW_WEEKS,
                "backlog": backlog,
                **context,
            },
        )
    return RedirectResponse(url=_page_url(proj.entry.name, backlog=backlog), status_code=303)


@router.post("/p/{slug}/queue/move")
def roadmap_move_queue_item(
    slug: str,
    db: ProjectDb,
    item: Annotated[str, Form()],
    position: Annotated[int, Form()],
    backlog: Annotated[bool, Form()] = False,
) -> RedirectResponse:
    """Поставить место очереди работ (``вид:ref``) на позицию; автор — ``human:web`` (COR-033)."""
    proj = get_project(slug)
    session, project_id = db
    try:
        kind, ref = queue_service.parse_address(item)
        queue_service.move(
            session,
            project_id=project_id,
            kind=kind,
            ref=ref,
            position=position,
            author="human:web",
            reason="web queue reorder",
        )
        session.commit()
    except queue_service.QueueError as exc:
        session.rollback()
        raise ValidationWebError(str(exc)) from exc
    url = _page_url(proj.entry.name, backlog=backlog)
    return RedirectResponse(url=f"{url}#work-queue", status_code=303)


def _page_url(name: str, *, backlog: bool) -> str:
    return f"/p/{name}/roadmap" + ("?backlog=1" if backlog else "")
