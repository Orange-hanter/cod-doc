"""Routines management page (PCA-919/920 follow-up UI)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, TypedDict

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from cod_doc.api.deps import ProjectDb, get_project
from cod_doc.api.web.assist_ui import SCREEN_ROUTINES, assist_target
from cod_doc.api.web.templates_env import templates
from cod_doc.services import routine_service

if TYPE_CHECKING:
    from cod_doc.domain.entities import OnFinding, RoutineRunStatus, RoutineTrigger

router = APIRouter()


def _next_fire(last_run_at: datetime | None, cron: str | None) -> datetime | None:
    """Estimate next firing time using the same cron logic as the daemon tick."""
    if not cron:
        return None
    if last_run_at is None:
        return datetime.now(UTC)
    base = last_run_at if last_run_at.tzinfo else last_run_at.replace(tzinfo=UTC)
    return routine_service._cron_next_fire(cron, base) or base + timedelta(minutes=60)


class _HistoryRow(TypedDict):
    started_at: datetime
    status: RoutineRunStatus
    findings_count: int


class _RoutineRow(TypedDict):
    next_fire_pct: int | None
    name: str
    check_name: str
    trigger: RoutineTrigger
    cron: str
    on_finding: OnFinding
    enabled: bool
    last_run_at: datetime | None
    last_run_status: RoutineRunStatus | None
    last_findings: int | None
    next_fire_at: datetime | None
    history: list[_HistoryRow]


@router.get("/p/{slug}/routines", response_class=HTMLResponse)
def routines_list(
    request: Request,
    slug: str,
    db: ProjectDb,
) -> HTMLResponse:
    """List all routines + recent runs for a project."""
    proj = get_project(slug)
    session, project_db_id = db

    routines = routine_service.list_routines(session, project_db_id)
    rows: list[_RoutineRow] = []
    for r in routines:
        try:
            history = routine_service.history(session, project_db_id, r.name, limit=5)
        except Exception:
            history = []
        last_run = history[0] if history else None
        next_fire = (
            _next_fire(last_run.started_at if last_run else None, r.cron) if r.enabled else None
        )
        next_fire_pct: int | None = None
        if next_fire is not None:
            now = datetime.now(UTC)
            delta_s = (next_fire - now).total_seconds()
            if 0 < delta_s < 3600:
                next_fire_pct = round(delta_s / 3600 * 100)
            elif delta_s <= 0:
                next_fire_pct = 0
        rows.append(
            {
                "next_fire_pct": next_fire_pct,
                "name": r.name,
                "check_name": r.check_name,
                "trigger": r.trigger,
                "cron": r.cron or "",
                "on_finding": r.on_finding,
                "enabled": r.enabled,
                "last_run_at": last_run.started_at if last_run else None,
                "last_run_status": last_run.status if last_run else None,
                "last_findings": last_run.findings_count if last_run else None,
                "next_fire_at": next_fire,
                "history": [
                    {
                        "started_at": h.started_at,
                        "status": h.status,
                        "findings_count": h.findings_count,
                    }
                    for h in history
                ],
            }
        )

    available_checks = sorted(routine_service.CHECK_CATALOG)

    return templates.TemplateResponse(
        request,
        "project/routines_list.html",
        {
            "assist_target": assist_target(screen=SCREEN_ROUTINES),
            "project": {"name": proj.entry.name},
            "routines": rows,
            "available_checks": available_checks,
            "on_finding_options": ["comment_only", "create_task", "update_existing_task"],
        },
    )


@router.post("/p/{slug}/routines/create", response_class=HTMLResponse)
def routine_create(
    request: Request,
    slug: str,
    db: ProjectDb,
    name: str = Form(...),
    check_name: str = Form(...),
    cron: str = Form("*/15 * * * *"),
    on_finding: str = Form("comment_only"),
) -> Response:
    proj = get_project(slug)
    session, project_db_id = db
    try:
        routine_service.create(
            session,
            project_id=project_db_id,
            name=name.strip(),
            check_name=check_name.strip(),
            trigger="cron",
            cron=cron.strip() or None,
            on_finding=on_finding,
            enabled=True,
        )
        session.commit()
    except Exception as exc:
        raise HTTPException(400, f"Cannot create routine: {exc}") from exc
    return RedirectResponse(url=f"/p/{proj.entry.name}/routines", status_code=303)


@router.post("/p/{slug}/routines/{name}/toggle")
def routine_toggle(
    request: Request,
    slug: str,
    name: str,
    db: ProjectDb,
) -> JSONResponse:
    """Flip enabled state."""
    session, project_db_id = db
    r = routine_service.get(session, project_db_id, name)
    if r is None:
        raise HTTPException(404, "Routine not found")
    routine_service.update_status(session, project_db_id, name, enabled=not r.enabled)
    session.commit()
    return JSONResponse({"name": name, "enabled": not r.enabled})


@router.post("/p/{slug}/routines/{name}/run")
def routine_run(
    request: Request,
    slug: str,
    name: str,
    db: ProjectDb,
) -> JSONResponse:
    """Fire a routine immediately (manual trigger)."""
    session, project_db_id = db
    try:
        run = routine_service.run_now(session, project_db_id, name)
    except routine_service.RoutineNotFoundError:
        raise HTTPException(404, "Routine not found") from None
    session.commit()
    return JSONResponse(
        {
            "name": name,
            "status": run.status,
            "findings_count": run.findings_count,
            "started_at": run.started_at.isoformat(),
        }
    )


@router.post("/p/{slug}/routines/{name}/delete")
def routine_delete(
    request: Request,
    slug: str,
    name: str,
    db: ProjectDb,
) -> Response:
    proj = get_project(slug)
    session, project_db_id = db
    try:
        routine_service.delete(session, project_db_id, name)
        session.commit()
    except routine_service.RoutineNotFoundError:
        raise HTTPException(404, "Routine not found") from None
    return RedirectResponse(url=f"/p/{proj.entry.name}/routines", status_code=303)
