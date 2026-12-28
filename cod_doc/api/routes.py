"""REST-маршруты для проектов, задач, конфигурации."""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request
from sqlalchemy.orm import Session

from cod_doc.agent.orchestrator import Orchestrator
from cod_doc.api import legacy_tasks
from cod_doc.api.deps import (
    daemon_is_running,
    ensure_loopback_client,
    get_config,
    get_engine_for_slug,
    get_project,
    resolve_engine,
    schema_mismatch_http_error,
    start_daemon,
    stop_daemon,
)
from cod_doc.api.schemas import ConfigUpdate, ProjectCreate, TaskCreate
from cod_doc.config import SECRET_FIELDS, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import TaskStatus, TaskType
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory
from cod_doc.services import project_health_service, project_stats, task_service
from cod_doc.services.project_lookup import find_project_id
from cod_doc.services.task_service import TaskAlreadyDoneError, TaskBlockedError

logger = logging.getLogger("cod_doc.api")

router = APIRouter(prefix="/api")


# ── Health / Config ───────────────────────────────────────────────────────────


@router.get("/health")
def health() -> dict[str, str | bool | int]:
    cfg = get_config()
    return {"status": "ok", "configured": cfg.is_configured, "projects": len(cfg.list_projects())}


@router.get("/config")
def read_config() -> dict[str, object]:
    cfg = get_config()
    data = cfg.model_dump()
    # ADO-096: секретов теперь несколько (LLM, Anthropic, эмбеддер) — вырезаем
    # по единому списку, чтобы следующий ключ не утёк по недосмотру.
    for field in SECRET_FIELDS:
        data.pop(field, None)
    return data


@router.patch("/config")
def update_config(update: ConfigUpdate, request: Request) -> dict[str, bool]:
    ensure_loopback_client(request)  # ADO-035: endpoint пишет LLM-ключ
    cfg = get_config()
    for field, value in update.model_dump(exclude_none=True).items():
        setattr(cfg, field, value)
    cfg.save()
    return {"updated": True}


# ── Projects ──────────────────────────────────────────────────────────────────


@router.get("/projects")
def list_projects() -> list[dict[str, object]]:
    cfg = get_config()
    return [
        {**entry.model_dump(), "stats": project_stats.stats_for_entry(entry)}
        for entry in cfg.list_projects()
    ]


@router.post("/projects", status_code=201)
def create_project(data: ProjectCreate) -> dict[str, str]:
    cfg = get_config()
    entry = ProjectEntry(**data.model_dump())
    cfg.add_project(entry)
    proj = Project(entry)
    proj.init()
    return {"created": entry.name}


@router.delete("/projects/{name}")
def delete_project(name: str) -> dict[str, str]:
    cfg = get_config()
    if not cfg.remove_project(name):
        raise HTTPException(404, f"Проект не найден: {name}")
    return {"deleted": name}


@router.get("/projects/{name}")
def read_project(name: str) -> dict[str, object]:
    proj = get_project(name)
    return {
        **proj.entry.model_dump(),
        "stats": project_stats.stats_for_entry(proj.entry),
        "master_exists": proj.entry.master_path.exists(),
    }


@router.get("/projects/{name}/master")
def read_master(name: str) -> dict[str, str]:
    proj = get_project(name)
    content = proj.read_master()
    if content is None:
        raise HTTPException(404, "MASTER.md не найден")
    return {"content": content}


@router.get("/projects/{name}/health")
def read_project_health(name: str) -> dict[str, object]:
    """Read-only DB health summary for automation and dashboards."""
    proj = get_project(name)
    engine = get_engine_for_slug(name)
    if engine is None:
        return {"project": name, **project_health_service.uninitialized_project_health()}

    factory = make_session_factory(engine)
    session = factory()
    try:
        project_id = find_project_id(session, name)
        if project_id is None:
            return {"project": name, **project_health_service.uninitialized_project_health()}
        return {
            "project": name,
            **project_health_service.build_project_health(
                session,
                project_id,
                root_path=Path(proj.entry.path),
            ),
        }
    finally:
        session.close()


# ── Tasks ─────────────────────────────────────────────────────────────────────
# ADO-037: legacy tasks-эндпоинты переведены с YAML-пути (core/project.py)
# на task_service — Revision + activity event + статус-машина. Проект без
# инициализированной state.db получает 409.

_SUPPORTED_PATCH_FIELDS = frozenset({"status", "result", "reason", "blocked_by", "waiting_for"})


def _id_list(value: object) -> list[str]:
    """``blocked_by`` из тела: список id или один id строкой."""
    if isinstance(value, str):
        return [value]
    return [str(v) for v in value] if isinstance(value, list) else []


def _opt_str(value: object) -> str | None:
    return None if value is None else str(value)


def _legacy_session(name: str) -> tuple[Session, ProjectId]:
    """(session, project_id) для DB-backed legacy-эндпоинтов или HTTP-ошибка."""
    resolution = resolve_engine(name)
    if resolution.schema_error is not None:
        # STO-026: схема БД разъехалась с головой — это не «проекта нет».
        raise schema_mismatch_http_error(name, resolution.schema_error)
    engine = resolution.engine
    if engine is None:
        raise HTTPException(
            409,
            f"Проект '{name}' не инициализирован в БД "
            "(нет .cod-doc/state.db — выполни alembic-миграцию проекта)",
        )
    factory = make_session_factory(engine)
    session = factory()
    project_id = find_project_id(session, name)
    if project_id is None:
        session.close()
        raise HTTPException(404, f"Проект не найден в БД: {name}")
    return session, project_id


@router.get("/projects/{name}/tasks")
def list_tasks(name: str, status: str | None = None) -> list[legacy_tasks.LegacyTaskPayload]:
    session, project_id = _legacy_session(name)
    try:
        try:
            status_filter = TaskStatus(status) if status else None
        except ValueError:
            raise HTTPException(400, f"Неизвестный статус: {status}") from None
        tasks = task_service.list_for_project(session, project_id, status=status_filter)
        tasks.sort(key=lambda t: legacy_tasks.priority_to_int(t.priority))
        return [legacy_tasks.to_legacy_dict(t) for t in tasks]
    finally:
        session.close()


@router.post("/projects/{name}/tasks", status_code=201)
def create_task(name: str, data: TaskCreate, request: Request) -> legacy_tasks.LegacyTaskPayload:
    author = legacy_tasks.request_author(request)
    session, project_id = _legacy_session(name)
    try:
        plan_id: int | None = None
        section_id: int | None = None
        rooted = data.story_id is not None or data.module is not None
        if not rooted:
            plan_id, section_id = legacy_tasks.ensure_legacy_plan(session, project_id)
        task = task_service.create(
            session,
            project_id=project_id,
            plan_id=plan_id,
            section_id=section_id,
            title=data.title,
            type=TaskType.FEATURE,
            priority=legacy_tasks.priority_from_int(data.priority),
            author=author,
            id_prefix=None if rooted else legacy_tasks.LEGACY_ID_PREFIX,
            description=data.description or None,
            story_id=data.story_id,
            module=data.module,
        )
        session.commit()
        payload = legacy_tasks.to_legacy_dict(task)
        payload["story_id"] = data.story_id
        return payload
    except ValueError as exc:
        session.rollback()
        raise HTTPException(422, str(exc)) from exc
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@router.patch("/projects/{name}/tasks/{task_id}")
def update_task(
    name: str, task_id: str, body: dict[str, object], request: Request
) -> legacy_tasks.LegacyTaskPayload:
    author = legacy_tasks.request_author(request)
    unknown = set(body) - _SUPPORTED_PATCH_FIELDS
    if unknown:
        raise HTTPException(422, f"Неподдерживаемые поля: {', '.join(sorted(unknown))}")
    session, project_id = _legacy_session(name)
    try:
        if task_service.get(session, task_id, project_id=project_id) is None:
            raise HTTPException(404, f"Задача не найдена: {task_id}")
        if "result" in body:
            task_service.log_progress(
                session,
                project_id=project_id,
                task_id=task_id,
                message=str(body["result"]),
                author=author,
            )
        if "status" in body:
            new_status = str(body["status"])
            try:
                if new_status == TaskStatus.DONE.value:
                    task_service.complete(
                        session,
                        project_id=project_id,
                        task_id=task_id,
                        author=author,
                        reason=str(body.get("result") or "via legacy REST"),
                    )
                else:
                    task_service.update_status(
                        session,
                        project_id=project_id,
                        task_id=task_id,
                        new_status=TaskStatus(new_status),
                        author=author,
                        reason=_opt_str(body.get("reason")),
                        strict=True,
                        blocked_by=_id_list(body.get("blocked_by")),
                        waiting_for=_opt_str(body.get("waiting_for")),
                    )
            except (ValueError, TaskAlreadyDoneError, TaskBlockedError) as exc:
                # Плюс StatusTransitionError и неизвестный статус (оба ValueError):
                # всё это конфликт с контрактом машины.
                raise HTTPException(409, str(exc)) from exc
        session.commit()
        task = task_service.get(session, task_id, project_id=project_id)
        assert task is not None
        return legacy_tasks.to_legacy_dict(task)
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


# ── Agent ─────────────────────────────────────────────────────────────────────


@router.post("/projects/{name}/run")
async def run_agent(name: str, background_tasks: BackgroundTasks) -> dict[str, bool | str]:
    """Запустить агент в фоне для проекта."""
    proj = get_project(name)
    cfg = get_config()
    if not cfg.is_configured:
        raise HTTPException(400, "API-ключ не настроен")

    async def _run() -> None:
        orch = Orchestrator(proj, cfg)
        async for event in orch.run_autonomous():
            logger.info(f"[{name}] {event.type}: {event.data}")

    background_tasks.add_task(_run)
    return {"started": True, "project": name}


# ── Daemon control ────────────────────────────────────────────────────────────


@router.get("/daemon/status")
def daemon_status() -> dict[str, object]:
    """Статус автономного агента."""
    cfg = get_config()
    return {
        "running": daemon_is_running(),
        "agent_enabled": cfg.agent_enabled,
        "projects": [
            {"name": e.name, "daemon_enabled": e.daemon_enabled} for e in cfg.list_projects()
        ],
    }


@router.post("/daemon/stop")
async def daemon_stop() -> dict[str, bool]:
    """Остановить автономного агента (без перезапуска контейнера)."""
    was_running = stop_daemon()
    return {"stopped": was_running, "running": False}


@router.post("/daemon/start")
async def daemon_start() -> dict[str, bool]:
    """Запустить автономного агента (если был остановлен)."""
    cfg = get_config()
    if not cfg.is_configured:
        raise HTTPException(400, "API-ключ не настроен")
    if not cfg.agent_enabled:
        raise HTTPException(400, "agent_enabled=False в конфиге — измени настройку сначала")
    started = start_daemon(log_callback=lambda m: logger.info(m))
    return {"started": started, "running": daemon_is_running()}


@router.post("/projects/{name}/daemon/stop")
def project_daemon_stop(name: str) -> dict[str, str | bool]:
    """Pause the autonomous agent for one project (ADO-110).

    Sets ``daemon_enabled=false`` so the next daemon tick skips this
    project. Does not abort an in-flight run and does not stop the global
    daemon process.
    """
    cfg = get_config()
    if cfg.get_project(name) is None:
        raise HTTPException(404, f"Проект не найден: {name}")
    try:
        entry = cfg.set_project_daemon_enabled(name, enabled=False)
    except KeyError as exc:
        raise HTTPException(
            400,
            "Project is not in the registry; daemon_enabled cannot be persisted.",
        ) from exc
    return {
        "name": entry.name,
        "daemon_enabled": False,
        "scope": "project",
        "global_daemon_running": daemon_is_running(),
    }


@router.post("/projects/{name}/daemon/start")
def project_daemon_start(name: str) -> dict[str, str | bool]:
    """Resume the autonomous agent for one project (ADO-110)."""
    cfg = get_config()
    if cfg.get_project(name) is None:
        raise HTTPException(404, f"Проект не найден: {name}")
    try:
        entry = cfg.set_project_daemon_enabled(name, enabled=True)
    except KeyError as exc:
        raise HTTPException(
            400,
            "Project is not in the registry; daemon_enabled cannot be persisted.",
        ) from exc
    return {
        "name": entry.name,
        "daemon_enabled": True,
        "scope": "project",
        "global_daemon_running": daemon_is_running(),
    }
