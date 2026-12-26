"""ProjectService — bootstrap a project's DB.

Wraps the bootstrap sequence so that Web UI / CLI / tests can all do the
same thing:

1. Ensure the on-disk `.cod-doc/` folder + `tasks.yaml` + `state.yaml` +
   `MASTER.md` exist (idempotent — see `cod_doc.core.project.Project.init`).
2. Run Alembic migrations against the DB the entry actually resolves to —
   embedded SQLite (creates `state.db` on first run) или hub-БД из
   `db_url` реестра (STO-027).
3. Insert a `ProjectModel` row whose `slug` matches the legacy config name
   so `try_open_project_db` can map slug → DB row.

Step 2 is done programmatically via `alembic.command.upgrade` — no shell-out,
no `alembic.ini` required at runtime. Migration scripts ship inside the
package under `cod_doc/infra/migrations/versions/*.py` and are picked up
automatically.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files
from typing import TYPE_CHECKING

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig

from cod_doc.core.project import Project
from cod_doc.domain.entities import Project as ProjectEntity
from cod_doc.infra.db import db_for_entry, db_url_for_entry, sqlite_file_path, transactional
from cod_doc.infra.hlc import self_replica
from cod_doc.infra.repositories import ProjectRepository

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.config import Config, ProjectEntry
    from cod_doc.domain.ids import ProjectId


class ProjectNotFoundError(LookupError):
    """Проекта с таким слагом нет в БД (подкласс ``LookupError`` — совместимость)."""


def row_id_for_slug(session: Session, slug: str) -> ProjectId:
    """``project.row_id`` по слагу; нет проекта в БД — `ProjectNotFoundError`.

    Для вызывающих вне MCP-слоя (встроенный оркестратор, легаси agent-тулы),
    которым нужен скоуп проекта для чтений по ``task_id`` / ``plan_scope``
    (AFT-023), — без зависимости на ``cod_doc.mcp.tools._db``.
    """
    proj = ProjectRepository(session).get_by_slug(slug)
    if proj is None or proj.row_id is None:
        raise ProjectNotFoundError(f"Project '{slug}' not in DB")
    return proj.row_id


@dataclass(slots=True)
class InitResult:
    """What `init_project` actually did, for surfacing in the UI."""

    db_existed: bool
    db_row_existed: bool
    files_created: bool


@dataclass(slots=True)
class MigrateResult:
    """Итог `alembic upgrade head` по одной записи реестра (STO-009)."""

    name: str
    db_url: str
    ok: bool
    error: str | None = None


def _alembic_config_for(db_url: str) -> AlembicConfig:
    """Build an in-memory Alembic config pointing at our packaged migrations."""
    cfg = AlembicConfig()
    scripts_path = files("cod_doc.infra.migrations")
    cfg.set_main_option("script_location", str(scripts_path))
    cfg.set_main_option("sqlalchemy.url", db_url)
    return cfg


def upgrade_url(db_url: str) -> None:
    """``alembic upgrade head`` по URL — для БД вне реестра (хранилище доступа, CLO-034)."""
    alembic_command.upgrade(_alembic_config_for(db_url), "head")


def migrate_entry(entry: ProjectEntry) -> MigrateResult:
    """Накатить голову миграций на ту БД, которую откроет ``db_for_entry``.

    STO-009: контейнерный bootstrap резолвил БД через ``resolve_db_url(root)``,
    то есть всегда по embedded-пути, и на hub-проекте мигрировал не ту базу,
    сообщая в лог `[migrate] ok`. Резолв здесь — общий (``db_url_for_entry``),
    а причина падения возвращается вызывающему, а не глотается.
    """
    db_url = db_url_for_entry(entry)
    try:
        db_path = sqlite_file_path(db_url)
        if db_path is not None:
            db_path.parent.mkdir(parents=True, exist_ok=True)
        alembic_command.upgrade(_alembic_config_for(db_url), "head")
    except Exception as exc:
        return MigrateResult(
            name=entry.name,
            db_url=db_url,
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
        )
    return MigrateResult(name=entry.name, db_url=db_url, ok=True)


def migrate_registered_projects(cfg: Config) -> list[MigrateResult]:
    """Миграции по всем записям реестра; одна упавшая не останавливает остальные."""
    return [migrate_entry(entry) for entry in cfg.list_projects()]


def _bootstrap_doc_tree(session: Session, project_id: ProjectId) -> None:
    """ADO-116: засеять дерево разделов документации при инициализации проекта.

    Идемпотентно (``init_tree`` пропускает существующие ключи), поэтому
    повторный ``project init`` дерево не перестраивает и ручные правки не
    затирает. Документы сюда не раскладываются: раскладка — отдельное
    решение, у неё своя команда с ``--dry-run``.
    """
    from cod_doc.services import doc_tree_service

    doc_tree_service.init_tree(session, project_id=project_id, author="system:init")


def _bootstrap_default_routines(session: Session, project_id: ProjectId) -> None:
    """PCA-914: Idempotently create default routines for a project.

    Default routines:
    - approval_stale (every 15 min): auto-expire pending approvals past expires_at.
    - question_links (daily, OQM-009): re-check links of open questions so
      ``curator_next`` sees broken ones without a manual ``question verify``.

    Uses an explicit existence check (instead of try/except + UniqueConstraint)
    because IntegrityError invalidates the surrounding session.
    """
    from sqlalchemy import select

    from cod_doc.infra.models import RoutineModel
    from cod_doc.services import routine_service

    for name, check_name, cron in _DEFAULT_ROUTINES:
        existing = session.execute(
            select(RoutineModel.row_id).where(
                RoutineModel.project_id == project_id,
                RoutineModel.name == name,
            )
        ).scalar_one_or_none()
        if existing is not None:
            continue
        routine_service.create(
            session,
            project_id=project_id,
            name=name,
            check_name=check_name,
            trigger="cron",
            cron=cron,
            on_finding="comment_only",
            enabled=True,
        )


#: (name, check, cron) рутин, которые заводит ``project init``.
_DEFAULT_ROUTINES: tuple[tuple[str, str, str], ...] = (
    ("approval_stale_default", "approval_stale", "*/15 * * * *"),
    ("question_links_daily", "question_links", "15 1 * * *"),
    # ACU-005: после всех ночных проверок. Без `curator_auto` в config.yaml
    # прогон сухой — рутина только считает план, поэтому заводится всегда.
    ("curator_sweep_nightly", "curator_sweep", "0 2 * * *"),
)


def init_project(entry: ProjectEntry) -> InitResult:
    """Idempotent bootstrap. Safe to call repeatedly.

    Returns an InitResult so callers can render a meaningful confirmation
    («DB already initialised», «Created from scratch», etc.).
    """
    # 1. Local files (tasks.yaml, state.yaml, MASTER.md, .cod-doc/, .gitignore)
    files_existed = entry.cod_doc_dir.exists() and (entry.cod_doc_dir / "tasks.yaml").exists()
    Project(entry).init()
    files_created = not files_existed

    # 2. Alembic upgrade. `state.db` is created by sqlite on first connection
    # by the alembic engine — even if absent before, this just creates it.
    # STO-027: мигрируем ту БД, которую откроет `db_for_entry` на шаге 3.
    # В hub-режиме (`db_url` в реестре) она лежит вне рабочего дерева; резолв
    # по embedded-пути создавал лишний пустой `.cod-doc/state.db` и ронял
    # шаг 3 на сверке alembic-головы ненакатанного hub'а.
    db_url = db_url_for_entry(entry)
    db_path = sqlite_file_path(db_url)
    if db_path is not None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    # Нефайловую БД (postgres) мы не создаём — она существует до init.
    db_existed = db_path.exists() if db_path is not None else True
    cfg = _alembic_config_for(db_url)
    alembic_command.upgrade(cfg, "head")

    # 3. ProjectModel row keyed by slug=entry.name (so `try_open_project_db`
    # can resolve URL-slug → DB row).
    factory, engine = db_for_entry(entry)
    db_row_existed: bool
    with transactional(factory) as session:
        existing = ProjectRepository(session).get_by_slug(entry.name)
        db_row_existed = existing is not None
        if existing is None:
            now = datetime.now(UTC)
            row = ProjectRepository(session).add(
                ProjectEntity(
                    slug=entry.name,
                    title=entry.name,
                    root_path=str(entry.root),
                    config={},
                )
            )
            row.created = now
            row.updated = now
            project_id = row.row_id
        else:
            project_id = existing.row_id

        # PCA-914: bootstrap default approval_stale routine (every 15 min).
        # Idempotent — uses unique (project_id, name) constraint.
        if project_id is not None:
            # CLO-005 (RFC 29 §10.1): своя реплика проекта — ровно одна
            # ``is_self = 1``; повторный init возвращает существующую.
            self_replica(session, project_id)
            _bootstrap_default_routines(session, project_id)
            _bootstrap_doc_tree(session, project_id)
    engine.dispose()

    return InitResult(
        db_existed=db_existed,
        db_row_existed=db_row_existed,
        files_created=files_created,
    )
