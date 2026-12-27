"""RoutineService — cron-style health checks (PCA-211, proposal 07).

This module owns the *data* + *execution* layer for routines. The
catalog of available checks lives in :data:`CHECK_CATALOG`; each entry
is a ``(callable, default_args)`` pair. The cron daemon (a separate
concern) periodically calls :func:`run_due` to execute the next batch.

For now we ship four built-in checks that wrap the existing
maintenance utilities:

- ``stale_refs``     — wraps ``hash_service.stale_refs``
- ``link_integrity`` — wraps ``link.verify``
- ``doc_drift``      — wraps ``doc.drift``
- ``task_stale``     — wraps ``task.stale``
- ``alembic_head``   — ADO-027 (F1): рабочая БД на head-миграции
- ``graph_health``   — ADO-205 (RFC 26 §5.3): циклы, немые/мёртвые/кросс-плановые
  рёбра, позиции и слаги секций планов; пишет находки в ``finding``
- ``adr_health``     — ADO-232: accepted ADR без ``decided_at``, proposed/accepted
  с пустым ``decision``; ARG-003: дата у proposed, черновик старше 30 дней,
  ``depends_on`` на снятое решение; пишет находки в ``finding``
- ``story_persona_missing`` — PER-008 (RFC 42 §3.7): история без исполнителя
  (``acted_by``), правило системы без адресата (``concerns``); пишет находки в
  ``finding``; без справочника ролей молчит и не сверяет
- ``question_links`` — OQM-009: перепроверка ссылок открытых вопросов; штампы
  ``resolved``/``broken_reason`` читает ``curator_next``
- ``assist_sweep``   — ASI-026 (RFC 37 §12.5): закрыть простаивающие сессии ассистента,
  удалить просроченные, ужать служебные реплики; детерминирована, без LLM
- ``forecast_snapshot`` — COR-056 (RFC 36 §3.2.6): сохранить прогноз очереди как план
  для таймлайна; раз в неделю, находок не даёт

Plus the meta-check from proposal 12:

- ``approval_stale`` — auto-cancels pending approvals past ``expires_at``

Public API
----------
- ``create / update / list / get / delete / run_now`` — CRUD + manual fire
- ``history(routine_id, limit)`` → recent RoutineRun rows
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from cod_doc.domain.ids import ProjectId

from sqlalchemy import select

from cod_doc.domain.entities import (
    ApprovalStatus,
    OnFinding,
    RoutineCatchUp,
    RoutineConcurrency,
    RoutineRunStatus,
    RoutineTrigger,
)
from cod_doc.domain.json_types import without_enums
from cod_doc.infra.models import (
    ApprovalModel,
    RoutineModel,
    RoutineRunModel,
)
from cod_doc.services import activity_service, request_identity
from cod_doc.services.run_id import get_current_run_id

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


VALID_TRIGGERS = frozenset(v.value for v in RoutineTrigger)
VALID_ON_FINDING = frozenset(v.value for v in OnFinding)
VALID_CONCURRENCY = frozenset(v.value for v in RoutineConcurrency)
VALID_CATCH_UP = frozenset(v.value for v in RoutineCatchUp)


class RoutineNotFoundError(LookupError):
    pass


@dataclass
class Routine:
    row_id: int
    project_id: ProjectId
    name: str
    enabled: bool
    trigger: RoutineTrigger
    cron: str | None
    check_name: str
    check_args: dict[str, object]
    on_finding: OnFinding
    concurrency: RoutineConcurrency
    catch_up: RoutineCatchUp
    created: datetime
    last_updated: datetime


@dataclass
class RoutineRun:
    row_id: int
    routine_id: int
    started_at: datetime
    finished_at: datetime | None
    status: RoutineRunStatus
    findings_count: int
    created_task_id: str | None
    error: str | None
    run_id: str | None


def _to_domain(m: RoutineModel) -> Routine:
    return Routine(
        row_id=m.row_id,
        project_id=m.project_id,
        name=m.name,
        enabled=m.enabled,
        trigger=m.trigger,
        cron=m.cron,
        check_name=m.check_name,
        check_args=m.check_args or {},
        on_finding=m.on_finding,
        concurrency=m.concurrency,
        catch_up=m.catch_up,
        created=m.created,
        last_updated=m.last_updated,
    )


def _run_to_domain(m: RoutineRunModel) -> RoutineRun:
    return RoutineRun(
        row_id=m.row_id,
        routine_id=m.routine_id,
        started_at=m.started_at,
        finished_at=m.finished_at,
        status=m.status,
        findings_count=m.findings_count,
        created_task_id=m.created_task_id,
        error=m.error,
        run_id=m.run_id,
    )


# --------------------------------------------------------------------------- #
# Check catalog                                                                #
# --------------------------------------------------------------------------- #


def _check_approval_stale(
    session: Session, project_id: ProjectId, **_: object
) -> Mapping[str, object]:
    """Find pending approvals past expires_at and mark them expired."""
    now = datetime.now(UTC)
    rows = list(
        session.execute(
            select(ApprovalModel).where(
                ApprovalModel.project_id == project_id,
                ApprovalModel.status == ApprovalStatus.PENDING,
                ApprovalModel.expires_at.is_not(None),
                ApprovalModel.expires_at < now,
            )
        ).scalars()
    )
    expired_ids: list[str] = []
    for a in rows:
        a.status = ApprovalStatus.EXPIRED
        a.resolved_at = now
        a.decision_comment = "expired by routine"
        expired_ids.append(a.approval_id)
        activity_service.emit(
            session,
            project_id,
            "approval.expired",
            actor_kind="routine",
            actor_id="approval_stale",
            scope_kind="approval",
            scope_id=a.approval_id,
            summary=f"Approval {a.approval_id} expired",
        )
    return {"expired_count": len(expired_ids), "expired_ids": expired_ids}


def _get_project_root(session: Session, project_id: ProjectId) -> Path | None:
    """Корень рабочей копии проекта (``project_root.resolve``); ``None`` — проекта нет."""
    from cod_doc.infra.models.project import ProjectModel
    from cod_doc.services import project_root

    project = session.get(ProjectModel, project_id)
    return project_root.resolve(project) if project is not None else None


def _check_curator_sweep(
    session: Session,
    project_id: ProjectId,
    *,
    max_auto: int | None = None,
    **_: object,
) -> Mapping[str, object]:
    """ACU-005 (RFC 28 §3.2): ночной прогон куратора как рутина.

    Режим — из реестра проектов, а не из аргументов рутины: включить запись
    должен владелец в ``config.yaml``, а не тот, кто заводит рутину.
    ``curator_auto`` выключен — прогон сухой (тот же план, ничего не пишет);
    ``curator_sync`` вдобавок пушит выгрузку в ветку ``curator/sync`` клона.
    Находки рутины — пункты, оставленные человеку.
    """
    from cod_doc.config import Config
    from cod_doc.infra.models.project import ProjectModel
    from cod_doc.services import curator_sweep_service

    project = session.get(ProjectModel, project_id)
    entry = Config.load().get_project(project.slug) if project is not None else None
    if entry is None:
        return {"findings": [], "findings_count": 0, "note": "project not in registry"}

    report = curator_sweep_service.sweep_project(
        session,
        project_id,
        entry=entry,
        apply=entry.curator_auto,
        sync=entry.curator_sync,
        propose=entry.curator_llm,
        max_auto=max_auto if max_auto is not None else curator_sweep_service.DEFAULT_MAX_AUTO,
    )
    return {
        **report.to_dict(),
        "mode": "apply" if entry.curator_auto else "dry_run",
        "sync_enabled": entry.curator_sync,
        "findings": report.reported,
        "findings_count": len(report.reported),
    }


def _check_stale_refs(session: Session, project_id: ProjectId, **_: object) -> Mapping[str, object]:
    """PCA-920: Scan MASTER.md hybrid references; report stale/missing files.

    Проверка — :func:`hash_service.stale_refs` (DEBT-009: реестр из БД, если
    ``MASTER.md`` — документ проекта), её же зовёт doc card куратора. Здесь
    остались резолв корня проекта и форма ответа routine.
    """
    from cod_doc.services import hash_service

    root = _get_project_root(session, project_id)
    if root is None:
        return {"findings": [], "note": "project not found"}

    # DEBT-009: реестр из БД, если MASTER.md — документ проекта.
    findings = hash_service.stale_refs(session, project_id, root / "MASTER.md", root)
    return {"findings": findings, "findings_count": len(findings)}


def _check_link_integrity(
    session: Session,
    project_id: ProjectId,
    *,
    limit: int = 500,
    **_: object,
) -> Mapping[str, object]:
    """PCA-920: Verify resolved links for all sections; report broken ones.

    Delegates to ``link_service.verify_section`` for each section. ``limit``
    режет строки ``findings``, а не обход: проверяются все секции, и
    ``findings_count`` — по всему корпусу (как ``doc_drift``, AFT-003).
    """
    from sqlalchemy import select as _select

    from cod_doc.infra.models.documents import DocumentModel, SectionModel
    from cod_doc.services import link_service

    sec_ids = (
        session.execute(
            _select(SectionModel.row_id)
            .join(DocumentModel, DocumentModel.row_id == SectionModel.document_id)
            .where(DocumentModel.project_id == project_id)
            .order_by(SectionModel.row_id)
        )
        .scalars()
        .all()
    )

    total_broken = 0
    broken_detail: list[dict[str, int]] = []
    for sid in sec_ids:
        report = link_service.verify_section(session, int(sid))
        if report.broken:
            broken_detail.append({"section_id": sid, "broken": report.broken})
            total_broken += report.broken

    return {
        "findings": broken_detail[:limit],
        "findings_count": total_broken,
        "sections_checked": len(sec_ids),
        "truncated": len(broken_detail) > limit,
    }


def _check_doc_drift(
    session: Session,
    project_id: ProjectId,
    *,
    limit: int = 200,
    **_: object,
) -> Mapping[str, object]:
    """PCA-920: Detect drift for all documents; report stale/missing exports.

    Delegates to ``projection_service.detect_project_drift``.
    """
    from cod_doc.services import projection_service

    root = _get_project_root(session, project_id)
    if root is None:
        return {
            "findings": [],
            "findings_count": 0,
            "total_docs": 0,
            "counts": {},
            "truncated": False,
            "note": "project root not found",
        }

    report = projection_service.detect_project_drift(
        session,
        project_id,
        root_path=root,
        limit=limit,
    )
    findings = [item.as_payload() for item in report.issues]

    return {
        "findings": findings,
        "findings_count": report.problem_count,
        "total_docs": report.total_docs,
        "counts": report.counts,
        "truncated": report.truncated,
    }


def _check_task_stale(
    session: Session,
    project_id: ProjectId,
    *,
    threshold_hours: float = 24.0,
    **_: object,
) -> Mapping[str, object]:
    """PCA-920: List in-progress tasks idle longer than threshold_hours.

    Delegates to ``task_service.list_stale_in_progress``.
    """
    from cod_doc.services import task_service

    stale = task_service.list_stale_in_progress(
        session, project_id, threshold_hours=threshold_hours
    )
    findings = [{"task_id": t.task_id, "title": t.title} for t in stale]
    return {"findings": findings, "findings_count": len(findings)}


def _check_alembic_head(
    session: Session, project_id: ProjectId, **_: object
) -> Mapping[str, object]:
    """ADO-027 (F1): the working DB must sit on a head revision.

    Compares the ``alembic_version`` table against the head(s) of the
    bundled migration scripts. A mismatch means migrations were written
    but never applied to this DB — exactly the F1 failure mode.
    """
    from importlib.resources import files

    from alembic.config import Config
    from alembic.script import ScriptDirectory
    from sqlalchemy import text as _text

    cfg = Config()
    cfg.set_main_option("script_location", str(files("cod_doc.infra") / "migrations"))
    heads = set(ScriptDirectory.from_config(cfg).get_heads())
    current: set[str] = set(
        session.execute(_text("SELECT version_num FROM alembic_version")).scalars().all()
    )

    behind = sorted(heads - current)
    findings = []
    if behind or not current:
        findings.append({"current": sorted(current), "heads": sorted(heads)})
    return {
        "findings": findings,
        "findings_count": len(findings),
        "current": sorted(current),
        "heads": sorted(heads),
    }


def _check_doc_unplaced(
    session: Session,
    project_id: ProjectId,
    *,
    limit: int = 50,
    **_: object,
) -> Mapping[str, object]:
    """ADO-116: документы, не разложенные по разделам дерева документации.

    Хаотичный импорт растворяется в корпусе бесследно, если про него никто не
    напоминает: документ находим поиском, но в навигации его нет. Проверка
    делает Инбокс видимым как находку, а не только как число на экране.

    Только раскладка. Наполненность раздела (``min_docs``) отсюда уехала в
    ``doc_node_health``: один и тот же ``under_filled`` считали сразу двое —
    эта проверка и рельс экрана документации, — а третье представление одного
    факта и есть то, от чего уходили в ADO-116. Здесь «где лежит», там «чего
    не написано».
    """
    from cod_doc.services import doc_tree_service

    nodes = doc_tree_service.list_nodes(session, project_id)
    if not nodes:
        # Дерева нет — говорить «не разложено» бессмысленно: раскладывать не
        # по чему. Это не находка, а состояние «фича не заведена».
        return {
            "findings": [],
            "findings_count": 0,
            "unplaced": 0,
            "note": "doc tree is not seeded",
        }

    unplaced = doc_tree_service.unplaced(session, project_id)
    findings: list[dict[str, str | None]] = [
        {"kind": "unplaced", "doc_key": key} for key in unplaced[:limit]
    ]
    return {
        "findings": findings,
        "findings_count": len(findings),
        "unplaced": len(unplaced),
        "truncated": len(unplaced) > limit,
    }


def _check_doc_node_health(
    session: Session,
    project_id: ProjectId,
    **_: object,
) -> Mapping[str, object]:
    """Пробелы в наполненности разделов: пусто, тонко, без намерения.

    Единственная проверка каталога, которая **пишет** — в таблицу ``finding``,
    чтобы пробел видел `curator_next` и можно было продвинуть его в задачу
    через `finding_promote`. Прецедент мутирующего чека в каталоге —
    ``_check_approval_stale``.

    LLM здесь не зовётся: рутина обязана быть детерминированной и работать без
    сети. Вердикт «покрывают ли документы раздела его intent» — отдельный
    проход по кнопке.
    """
    from cod_doc.services import doc_node_health

    slug = _project_slug(session, project_id)
    result = doc_node_health.sync(session, project_id=project_id, project_slug=slug)
    if not result.seeded:
        return {
            "findings": [],
            "findings_count": 0,
            "note": "doc tree is not seeded",
        }
    # Находка в отчёте прогона одна и сводная: детали лежат в таблице
    # `finding`, а дублировать их сюда значит завести второе представление.
    return {
        "findings": [result.as_dict()] if result.issues else [],
        "findings_count": result.issues,
        **result.as_dict(),
    }


def _check_graph_health(
    session: Session,
    project_id: ProjectId,
    **_: object,
) -> Mapping[str, object]:
    """ADO-205: здоровье графа задач — циклы, рёбра, секции планов.

    Как и ``_check_doc_node_health``, пишет в таблицу ``finding`` (партиция
    ``source_ref='graph_health'``), откуда находки забирает `curator_next`.
    Правила детерминированы, сеть не нужна.
    """
    from cod_doc.services import graph_health

    slug = _project_slug(session, project_id)
    result = graph_health.sync(session, project_id=project_id, project_slug=slug)
    # Сводная находка, как у doc_node_health: детали живут в таблице `finding`.
    return {
        "findings": [result] if result["issues"] else [],
        "findings_count": result["issues"],
        **result,
    }


def _check_adr_health(
    session: Session,
    project_id: ProjectId,
    **_: object,
) -> Mapping[str, object]:
    """ADO-232/ARG-003: пробелы реестра ADR — accepted без даты, пустое решение,
    дата у proposed, долгий черновик, опора на снятое решение.

    Пишет в ``finding`` (партиция ``source_ref='adr_health'``), откуда
    находки забирает `curator_next`. Правила детерминированы.
    """
    from cod_doc.services import adr_health

    slug = _project_slug(session, project_id)
    result = adr_health.sync(session, project_id=project_id, project_slug=slug)
    return {
        "findings": [result] if result["issues"] else [],
        "findings_count": result["issues"],
        **result,
    }


def _check_story_persona_missing(
    session: Session,
    project_id: ProjectId,
    **_: object,
) -> Mapping[str, object]:
    """PER-008: истории без исполнителя и правила системы без адресата.

    Пишет в ``finding`` (партиция ``source_ref='story_persona_missing'``),
    откуда находки забирает `curator_next`. Правила детерминированы.
    """
    from cod_doc.services import story_persona_missing

    slug = _project_slug(session, project_id)
    result = story_persona_missing.sync(session, project_id=project_id, project_slug=slug)
    if not result["catalog"]:
        return {"findings": [], "findings_count": 0, "note": "persona catalog is empty"}
    return {
        "findings": [result] if result["issues"] else [],
        "findings_count": result["issues"],
        **result,
    }


def _check_question_links(
    session: Session,
    project_id: ProjectId,
    *,
    limit: int = 50,
    **_: object,
) -> Mapping[str, object]:
    """OQM-009: перепроверить ссылки всех вопросов проекта.

    ``curator_next`` показывает битые ссылки вопросов по штампам последней
    проверки (``resolved`` / ``broken_reason`` / ``last_checked`` на ребре).
    Без этой рутины штампы обновлялись только ручным ``question verify``, и
    переехавший файл или удалённая задача оставались невидимыми. Проверка
    пишет только эти штампы — производное состояние, без ревизий, как и сам
    ``verify_links``.
    """
    from cod_doc.services import question_service

    report = question_service.verify_links(session, project_id=project_id)
    findings: list[dict[str, str | None]] = [
        {
            "question_id": b.question_id,
            "to_kind": b.to_kind,
            "to_ref": b.to_ref,
            "broken_reason": b.broken_reason,
        }
        for b in report.broken_links[:limit]
    ]
    return {
        "findings": findings,
        "findings_count": report.broken,
        "checked": report.checked,
        "ok": report.ok,
        "unchecked": report.unchecked,
        "truncated": report.broken > limit,
    }


def _project_slug(session: Session, project_id: ProjectId) -> str:
    from cod_doc.infra.repositories import ProjectRepository

    project = ProjectRepository(session).get(project_id)
    return project.slug if project is not None else str(project_id)


CheckFn = Callable[..., Mapping[str, object]]


def _check_sync(session: Session, project_id: ProjectId, **kwargs: str) -> Mapping[str, object]:
    """RFC 29 §3.9 (CLO-040): автосинк — ``pull``, затем ``push`` (``sync_service.routine``)."""
    from cod_doc.services.sync_service.routine import check_sync

    return check_sync(session, project_id, **kwargs)


def _check_assist_sweep(
    session: Session, project_id: ProjectId, **_: object
) -> Mapping[str, object]:
    """ASI-026: ``assist_service.sessions.sweep`` по срокам ``cfg.assist.retention``.

    Уровень доступа ``off`` — проверка ничего не делает и не пишет.
    """
    from dataclasses import asdict

    from cod_doc.config import Config
    from cod_doc.domain.entities import AssistAccessLevel
    from cod_doc.services.assist_service import policy, sessions

    cfg = Config.load()
    if policy.policy_get(session, project_id, cfg=cfg).effective_level is AssistAccessLevel.OFF:
        return {"skipped": "assist disabled"}
    return asdict(sessions.sweep(session, project_id, cfg=cfg))


def _check_forecast_snapshot(
    session: Session, project_id: ProjectId, **_: object
) -> Mapping[str, object]:
    """COR-056: сохранить прогноз очереди — план, с которым сравнивает таймлайн."""
    from cod_doc.services import forecast_snapshot_service

    return {"taken": forecast_snapshot_service.take(session, project_id, now=datetime.now(UTC))}


#: Проверки, которые сами ходят в сеть и пишут своими транзакциями (CLO-040):
#: ``run_now`` фиксирует транзакцию рутины до вызова. На SQLite открытая запись
#: рутины (строка ``routine_run``) иначе держала бы блокировку, и запись
#: ``pull``/``push`` через свою сессию упёрлась бы в ``database is locked``.
OWN_TRANSACTION_CHECKS: frozenset[str] = frozenset({"sync"})

CHECK_CATALOG: dict[str, CheckFn] = {
    "approval_stale": _check_approval_stale,
    "stale_refs": _check_stale_refs,
    "link_integrity": _check_link_integrity,
    "doc_drift": _check_doc_drift,
    "curator_sweep": _check_curator_sweep,
    "doc_unplaced": _check_doc_unplaced,
    "doc_node_health": _check_doc_node_health,
    "graph_health": _check_graph_health,
    "adr_health": _check_adr_health,
    "story_persona_missing": _check_story_persona_missing,
    "question_links": _check_question_links,
    "task_stale": _check_task_stale,
    "alembic_head": _check_alembic_head,
    "sync": _check_sync,
    "assist_sweep": _check_assist_sweep,
    "forecast_snapshot": _check_forecast_snapshot,
}


# --------------------------------------------------------------------------- #
# CRUD                                                                         #
# --------------------------------------------------------------------------- #


def create(
    session: Session,
    project_id: ProjectId,
    *,
    name: str,
    check_name: str,
    trigger: str = "cron",
    cron: str | None = None,
    check_args: dict[str, object] | None = None,
    on_finding: str = "comment_only",
    concurrency: str = "skip",
    catch_up: str = "run_latest",
    enabled: bool = True,
) -> Routine:
    if trigger not in VALID_TRIGGERS:
        raise ValueError(f"trigger must be one of {sorted(VALID_TRIGGERS)}")
    if on_finding not in VALID_ON_FINDING:
        raise ValueError(f"on_finding must be one of {sorted(VALID_ON_FINDING)}")
    if concurrency not in VALID_CONCURRENCY:
        raise ValueError(f"concurrency must be one of {sorted(VALID_CONCURRENCY)}")
    if catch_up not in VALID_CATCH_UP:
        raise ValueError(f"catch_up must be one of {sorted(VALID_CATCH_UP)}")
    if check_name not in CHECK_CATALOG:
        raise ValueError(f"unknown check_name {check_name!r}; known: {sorted(CHECK_CATALOG)}")
    if trigger == "cron" and not cron:
        raise ValueError("trigger='cron' requires a cron expression")
    if trigger == "cron" and _cron_next_fire(cron, datetime.now(UTC)) is None:
        # WRK-014: tick запустил бы такую рутину по запасному правилу — каждый час.
        raise ValueError(
            f"cron {cron!r} is not a valid schedule or never fires within a year; expected "
            "5 fields 'minute hour day month weekday' in numbers, e.g. '0 9 * * *' or "
            "'*/15 * * * *'"
        )

    m = RoutineModel(
        project_id=project_id,
        name=name,
        enabled=enabled,
        trigger=RoutineTrigger(trigger),
        cron=cron,
        check_name=check_name,
        check_args=check_args or {},
        on_finding=OnFinding(on_finding),
        concurrency=RoutineConcurrency(concurrency),
        catch_up=RoutineCatchUp(catch_up),
    )
    session.add(m)
    session.flush()
    return _to_domain(m)


def get(session: Session, project_id: ProjectId, name: str) -> Routine | None:
    m = session.execute(
        select(RoutineModel).where(
            RoutineModel.project_id == project_id,
            RoutineModel.name == name,
        )
    ).scalar_one_or_none()
    return _to_domain(m) if m is not None else None


def list_routines(
    session: Session,
    project_id: ProjectId,
    *,
    enabled_only: bool = False,
) -> list[Routine]:
    stmt = select(RoutineModel).where(RoutineModel.project_id == project_id)
    if enabled_only:
        stmt = stmt.where(RoutineModel.enabled.is_(True))
    rows = session.execute(stmt.order_by(RoutineModel.name)).scalars()
    return [_to_domain(m) for m in rows]


def update_status(
    session: Session,
    project_id: ProjectId,
    name: str,
    *,
    enabled: bool,
) -> Routine:
    m = session.execute(
        select(RoutineModel).where(
            RoutineModel.project_id == project_id,
            RoutineModel.name == name,
        )
    ).scalar_one_or_none()
    if m is None:
        raise RoutineNotFoundError(f"Routine {name!r} not found.")
    m.enabled = enabled
    m.last_updated = datetime.now(UTC)
    session.flush()
    return _to_domain(m)


def delete(session: Session, project_id: ProjectId, name: str) -> None:
    m = session.execute(
        select(RoutineModel).where(
            RoutineModel.project_id == project_id,
            RoutineModel.name == name,
        )
    ).scalar_one_or_none()
    if m is None:
        raise RoutineNotFoundError(f"Routine {name!r} not found.")
    session.delete(m)
    session.flush()


# --------------------------------------------------------------------------- #
# Execution                                                                    #
# --------------------------------------------------------------------------- #


#: Сколько прогон может висеть в ``running``, прежде чем его сочтут брошенным.
#: Самая долгая проверка (``curator_sweep`` с LLM) укладывается в минуты; сутки
#: с запасом отделяют живой прогон от строки, которую процесс оставил, умерев
#: посреди проверки (``finally`` не успел), — а при ``concurrency='skip'`` такая
#: строка глушила рутину навсегда: ``adr_health_daily`` молчал с 2026-09-29.
STALE_RUN_AGE = timedelta(hours=24)


def _release_stale_run(run: RoutineRunModel, *, now: datetime | None = None) -> bool:
    """Пометить брошенный ``running`` как ``failed``; ``True`` — пометили."""
    started = run.started_at
    if started.tzinfo is None:
        started = started.replace(tzinfo=UTC)
    moment = now or datetime.now(UTC)
    if moment - started <= STALE_RUN_AGE:
        return False
    run.status = RoutineRunStatus.FAILED
    run.finished_at = moment
    run.error = (
        f"stale: running since {started.isoformat()} without finishing; "
        f"released after {STALE_RUN_AGE} by the next run"
    )
    return True


def _findings(result: Mapping[str, object]) -> list[object]:
    findings = result.get("findings")
    return findings if isinstance(findings, list) else []


def _findings_count(result: Mapping[str, object]) -> int:
    """Счётчик находок из ответа проверки: явный, иначе длина списка."""
    count = result.get("findings_count") or result.get("expired_count")
    return count if isinstance(count, int) else len(_findings(result))


def run_now(session: Session, project_id: ProjectId, name: str) -> RoutineRun:
    """Manually fire a routine and persist a RoutineRun row.

    Concurrency policy 'skip': if there's an existing 'running' run for
    this routine, this call returns the existing row with status='skipped'
    instead of starting a new one.

    Под Bearer-токеном (RFC 29 §3.8) запустить может роль writer+, а пишет
    рутина от своего имени (``actor_id=routine.name``) — так же, как из
    демона-планировщика. Поэтому сверка ``author`` с владельцем токена для
    её записей снята (``request_identity.suspended``), а сам владелец ложится
    в ``routine.fired`` как ``triggered_by``.
    """
    caller = request_identity.check_write_role()
    with request_identity.suspended():
        return _run(session, project_id, name, triggered_by=caller.handle if caller else None)


def _run(
    session: Session,
    project_id: ProjectId,
    name: str,
    *,
    triggered_by: str | None,
) -> RoutineRun:
    routine = session.execute(
        select(RoutineModel).where(
            RoutineModel.project_id == project_id,
            RoutineModel.name == name,
        )
    ).scalar_one_or_none()
    if routine is None:
        raise RoutineNotFoundError(f"Routine {name!r} not found.")

    if routine.concurrency == RoutineConcurrency.SKIP:
        existing = session.execute(
            select(RoutineRunModel).where(
                RoutineRunModel.routine_id == routine.row_id,
                RoutineRunModel.status == RoutineRunStatus.RUNNING,
            )
        ).scalar_one_or_none()
        if existing is not None and not _release_stale_run(existing):
            return _run_to_domain(existing)

    run_row = RoutineRunModel(
        routine_id=routine.row_id,
        status=RoutineRunStatus.RUNNING,
        run_id=get_current_run_id(),
    )
    session.add(run_row)
    session.flush()

    activity_service.emit(
        session,
        project_id,
        "routine.fired",
        actor_kind="routine",
        actor_id=routine.name,
        scope_kind="routine",
        scope_id=routine.name,
        payload={"triggered_by": triggered_by} if triggered_by else None,
        summary=f"Routine {routine.name!r} fired",
    )

    check_fn = CHECK_CATALOG[routine.check_name]
    if routine.check_name in OWN_TRANSACTION_CHECKS:
        # Строка «running» и routine.fired фиксируются до сети (CLO-040).
        session.commit()
    try:
        result = check_fn(session, project_id, **(routine.check_args or {}))
        findings_count = _findings_count(result)
        run_row.findings_count = findings_count
        run_row.status = RoutineRunStatus.DONE
        run_row.finished_at = datetime.now(UTC)
        if findings_count > 0:
            activity_service.emit(
                session,
                project_id,
                "routine.found_issue",
                actor_kind="routine",
                actor_id=routine.name,
                scope_kind="routine",
                scope_id=routine.name,
                payload={"findings_count": findings_count, "result": result},
                summary=f"Routine {routine.name!r}: {findings_count} finding(s)",
            )
            # PCA-922: on_finding policy
            if routine.on_finding == OnFinding.UPDATE_EXISTING_TASK:
                created_task_id = _update_or_create_finding_task(
                    session,
                    project_id,
                    routine,
                    result,
                )
                if created_task_id:
                    run_row.created_task_id = created_task_id
            elif routine.on_finding == OnFinding.CREATE_TASK:
                # ADO-054: previously validated but silently no-op.
                created_task_id = _create_finding_task(
                    session,
                    project_id,
                    routine,
                    result,
                )
                if created_task_id:
                    run_row.created_task_id = created_task_id
    except Exception as exc:  # defensive guard (covered by test_degraded_paths)
        run_row.status = RoutineRunStatus.FAILED
        run_row.error = repr(exc)
        run_row.finished_at = datetime.now(UTC)
        raise
    finally:
        session.flush()

    return _run_to_domain(run_row)


# --------------------------------------------------------------------------- #
# Scheduler tick (PCA-919)                                                     #
# --------------------------------------------------------------------------- #

_CRON_FIELD_RANGES = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
_CRON_FIELDS_COUNT = 5
_CRON_SUNDAY = 7  # cron принимает и 0, и 7 как воскресенье
_CRON_LOOKAHEAD_DAYS = 366


def _parse_cron_field(field: str, lo: int, hi: int) -> set[int] | None:
    """Parse one cron field (``*``, ``*/N``, ``a``, ``a-b``, ``a-b/N``, lists)
    into a set of allowed values; ``None`` when invalid."""
    out: set[int] = set()
    try:
        for part in field.split(","):
            step = 1
            if "/" in part:
                part, s = part.split("/", 1)
                step = int(s)
                if step < 1:
                    return None
            if part in ("*", ""):
                start, end = lo, hi
            elif "-" in part:
                a, b = part.split("-", 1)
                start, end = int(a), int(b)
            else:
                start = end = int(part)
            if start < lo or end > hi or start > end:
                return None
            out.update(range(start, end + 1, step))
    except ValueError:
        return None
    return out or None


def _cron_next_fire(cron: str | None, after: datetime) -> datetime | None:
    """ADO-028 (F2): next fire time strictly after ``after`` (UTC-aware).

    Full 5-field cron with standard dom/dow OR-semantics (when both are
    restricted, either may match; ``7`` is Sunday, same as ``0``).
    Returns ``None`` for expressions that are unparseable or do not fire
    within a year: ``create`` rejects them, ``tick`` falls back to a safe
    hourly interval for rows stored before that check (WRK-014).
    """
    if not cron:
        return None
    fields = cron.split()
    if len(fields) != _CRON_FIELDS_COUNT:
        return None
    parsed = [
        _parse_cron_field(f, lo, hi) for f, (lo, hi) in zip(fields, _CRON_FIELD_RANGES, strict=True)
    ]
    if any(p is None for p in parsed):
        return None
    minute, hour, dom, month, dow = (p for p in parsed if p is not None)
    dow = {0 if v == _CRON_SUNDAY else v for v in dow}

    dom_restricted = fields[2] != "*"
    dow_restricted = fields[4] != "*"

    t = _as_utc(after).replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = t + timedelta(days=_CRON_LOOKAHEAD_DAYS)
    while t <= limit:
        if t.minute in minute and t.hour in hour and t.month in month:
            dom_ok = t.day in dom
            dow_ok = ((t.weekday() + 1) % 7) in dow  # python Mon=0 → cron Sun=0
            if dom_restricted and dow_restricted:
                day_ok = dom_ok or dow_ok
            elif dom_restricted:
                day_ok = dom_ok
            elif dow_restricted:
                day_ok = dow_ok
            else:
                day_ok = True
            if day_ok:
                return t
        t += timedelta(minutes=1)
    return None


def _as_utc(ts: datetime) -> datetime:
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)


def tick(session: Session, project_id: ProjectId) -> list[str]:
    """PCA-919: Fire all overdue cron routines for a project.

    Called once per daemon cycle.  For each enabled routine with
    ``trigger='cron'``, computes the next fire time strictly after the
    last ``started_at`` (ADO-028: full cron semantics — ``47 9 * * *``
    fires once a day at 09:47, not hourly).  Fires via ``run_now`` when
    that time has passed (or the routine has never run).  Unparseable
    cron expressions fall back to a safe hourly interval.

    Returns the list of routine names that were fired.
    """
    now = datetime.now(UTC)
    fired: list[str] = []

    routines = list(
        session.execute(
            select(RoutineModel).where(
                RoutineModel.project_id == project_id,
                RoutineModel.trigger == RoutineTrigger.CRON,
                RoutineModel.enabled.is_(True),
            )
        ).scalars()
    )

    for routine in routines:
        last_run = session.execute(
            select(RoutineRunModel.started_at)
            .where(RoutineRunModel.routine_id == routine.row_id)
            .order_by(RoutineRunModel.started_at.desc())
            .limit(1)
        ).scalar_one_or_none()

        if last_run is not None:
            nxt = _cron_next_fire(routine.cron, _as_utc(last_run))
            if nxt is None:
                # Unparseable / never-fires expression — legacy safe default.
                if (now - _as_utc(last_run)) < timedelta(minutes=60):
                    continue
            elif nxt > now:
                continue  # not yet due

        try:
            run_now(session, project_id, routine.name)
            fired.append(routine.name)
        except Exception:
            pass  # run_now handles its own error logging / status

    return fired


def history(
    session: Session,
    project_id: ProjectId,
    name: str,
    *,
    limit: int = 20,
) -> list[RoutineRun]:
    routine = session.execute(
        select(RoutineModel).where(
            RoutineModel.project_id == project_id,
            RoutineModel.name == name,
        )
    ).scalar_one_or_none()
    if routine is None:
        raise RoutineNotFoundError(f"Routine {name!r} not found.")
    rows = session.execute(
        select(RoutineRunModel)
        .where(RoutineRunModel.routine_id == routine.row_id)
        .order_by(RoutineRunModel.started_at.desc(), RoutineRunModel.row_id.desc())
        .limit(limit)
    ).scalars()
    return [_run_to_domain(r) for r in rows]


# --------------------------------------------------------------------------- #
# on_finding=update_existing_task helper (PCA-922)                              #
# --------------------------------------------------------------------------- #


def _signature_for_routine(routine_name: str) -> str:
    """Stable signature embedded in finding-task descriptions for dedup."""
    return f"<!-- routine:{routine_name} -->"


def _update_or_create_finding_task(
    session: Session,
    project_id: ProjectId,
    routine: RoutineModel,
    result: Mapping[str, object],
) -> str | None:
    """PCA-922: Find an open task with the routine's signature; update it.

    If no such task exists, create one. The signature is a hidden HTML
    comment in the description so it survives re-renders without affecting
    visible text.

    Returns the task_id of the touched task, or None on failure.
    """
    from sqlalchemy import select as _select

    from cod_doc.infra.models import TaskModel

    sig = _signature_for_routine(routine.name)
    findings = _findings(result)
    summary = (
        f"Routine `{routine.name}` reported {len(findings)} finding(s).\n\n"
        f"Latest result: {without_enums(findings[:5])!r}\n\n{sig}"
    )

    # Look for an existing OPEN task with the signature in description.
    open_statuses = ("pending", "todo", "in-progress", "in_progress", "in_review", "blocked")
    existing = session.execute(
        _select(TaskModel)
        .where(
            TaskModel.project_id == project_id,
            TaskModel.status.in_(open_statuses),
            TaskModel.description.like(f"%{sig}%"),
        )
        .order_by(TaskModel.row_id.desc())
        .limit(1)
    ).scalar_one_or_none()

    if existing is not None:
        existing.description = summary
        existing.last_updated = datetime.now(UTC)
        session.flush()
        activity_service.emit(
            session,
            project_id,
            "task.updated_by_routine",
            actor_kind="routine",
            actor_id=routine.name,
            scope_kind="task",
            scope_id=existing.task_id,
            summary=f"Routine {routine.name!r} updated open task {existing.task_id}",
        )
        return existing.task_id

    # No open task — create one.
    return _create_finding_task(session, project_id, routine, result)


def _create_finding_task(
    session: Session,
    project_id: ProjectId,
    routine: RoutineModel,
    result: Mapping[str, object],
) -> str | None:
    """ADO-054: always create a NEW task for the finding (no dedup).

    This is the ``on_finding='create_task'`` policy — unlike
    ``_update_or_create_finding_task`` every firing lands a fresh task.
    The routine's plan/section is picked from the latest task in the project
    (best-effort) so the new task lands somewhere sensible.

    Returns the task_id of the created task, or None on failure.
    """
    from sqlalchemy import select as _select

    from cod_doc.domain.entities import Priority, TaskType
    from cod_doc.infra.models import PlanModel, TaskModel
    from cod_doc.services import task_service

    sig = _signature_for_routine(routine.name)
    findings = _findings(result)
    summary = (
        f"Routine `{routine.name}` reported {len(findings)} finding(s).\n\n"
        f"Latest result: {without_enums(findings[:5])!r}\n\n{sig}"
    )
    # План берётся у последней задачи проекта, чей план — этого же проекта:
    # `task_service.create` отвергает план чужого проекта (AFT-022), и легаси-
    # задача в чужом плане иначе молча обнуляла бы политику create_task.
    fallback = session.execute(
        _select(TaskModel)
        .join(PlanModel, PlanModel.row_id == TaskModel.plan_id)
        .where(TaskModel.project_id == project_id, PlanModel.project_id == project_id)
        .order_by(TaskModel.row_id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if fallback is None:
        return None

    try:
        new_task = task_service.create(
            session,
            project_id=project_id,
            plan_id=fallback.plan_id,
            section_id=fallback.section_id,
            title=f"Routine finding: {routine.name}",
            type=TaskType.CHORE,
            priority=Priority.MEDIUM,
            description=summary,
            author=f"routine:{routine.name}",
            id_prefix="ROU",
        )
        return new_task.task_id
    except Exception:
        return None
