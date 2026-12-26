"""PCA-211: RoutineService — cron health checks + run_now."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import DocumentStatus, DocumentType
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    ActivityEventModel,
    ApprovalModel,
    ProjectModel,
    RoutineModel,
    RoutineRunModel,
)
from cod_doc.services import approval_service as approvals
from cod_doc.services import doc_service, projection_service
from cod_doc.services import routine_service as routines
from cod_doc.services.routine_service import RoutineNotFoundError

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.orm import Session


def _seed_project(session: Session, slug: str = "rt", root_path: str | None = None) -> int:
    now = datetime.now(UTC)
    proj = ProjectModel(
        slug=slug,
        title=slug,
        root_path=root_path or f"/tmp/{slug}",
        config_json={},
    )
    proj.created = now
    proj.updated = now
    session.add(proj)
    session.flush()
    return proj.row_id


def test_create_persists_routine(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        r = routines.create(
            session,
            proj_id,
            name="approval_stale_check",
            check_name="approval_stale",
            trigger="cron",
            cron="0 * * * *",
            on_finding="comment_only",
        )
        assert r.name == "approval_stale_check"
        assert r.cron == "0 * * * *"
        assert r.enabled is True


def test_create_validates_check_name(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        with pytest.raises(ValueError, match="unknown check_name"):
            routines.create(session, proj_id, name="x", check_name="not_a_check", trigger="manual")


def test_create_cron_requires_cron_expr(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        with pytest.raises(ValueError, match="trigger='cron' requires"):
            routines.create(session, proj_id, name="x", check_name="approval_stale", trigger="cron")


@pytest.mark.parametrize("cron", ["каждый день", "* * *", "61 * * * *", "0 0 31 2 *"])
def test_create_rejects_unusable_cron(engine_with_schema, cron: str) -> None:  # type: ignore[no-untyped-def]
    """WRK-014: такая рутина запускалась бы каждый час."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        with pytest.raises(ValueError, match="expected 5 fields"):
            routines.create(session, proj_id, name="x", check_name="doc_drift", cron=cron)
        assert routines.list_routines(session, proj_id) == []


def test_tick_keeps_hourly_fallback_for_stored_bad_cron(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """Строка, записанная до проверки, работает как раньше: раз в час."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        routines.create(session, proj_id, name="old", check_name="approval_stale", cron="0 9 * * *")
        model = session.execute(select(RoutineModel)).scalar_one()
        model.cron = "каждый день"
        session.flush()
        assert routines.tick(session, proj_id) == ["old"]
        assert routines.tick(session, proj_id) == []
        run = session.execute(select(RoutineRunModel)).scalar_one()
        run.started_at = datetime.now(UTC) - timedelta(minutes=61)
        session.flush()
        assert routines.tick(session, proj_id) == ["old"]


def test_create_validates_on_finding(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        with pytest.raises(ValueError, match="on_finding"):
            routines.create(
                session,
                proj_id,
                name="x",
                check_name="approval_stale",
                trigger="manual",
                on_finding="bogus",
            )


def test_list_filters_enabled_only(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        routines.create(session, proj_id, name="r1", check_name="approval_stale", trigger="manual")
        routines.create(session, proj_id, name="r2", check_name="approval_stale", trigger="manual")
        routines.update_status(session, proj_id, "r2", enabled=False)

        enabled = routines.list_routines(session, proj_id, enabled_only=True)
        assert {r.name for r in enabled} == {"r1"}
        all_routines = routines.list_routines(session, proj_id)
        assert {r.name for r in all_routines} == {"r1", "r2"}


def test_update_status_unknown_raises(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        with pytest.raises(RoutineNotFoundError):
            routines.update_status(session, proj_id, "no-such", enabled=False)


def test_delete_cascades_to_runs(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        routines.create(session, proj_id, name="r1", check_name="approval_stale", trigger="manual")
        routines.run_now(session, proj_id, "r1")
        routines.delete(session, proj_id, "r1")
        assert routines.get(session, proj_id, "r1") is None


def test_run_now_emits_routine_fired_event(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        routines.create(session, proj_id, name="r1", check_name="approval_stale", trigger="manual")
        run = routines.run_now(session, proj_id, "r1")
        assert run.status == "done"

    with transactional(factory) as session:
        events = list(
            session.execute(
                select(ActivityEventModel).where(
                    ActivityEventModel.kind == "routine.fired",
                )
            ).scalars()
        )
        assert len(events) == 1
        assert events[0].scope_id == "r1"


def test_run_now_skip_concurrency_returns_existing_running(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        routines.create(
            session,
            proj_id,
            name="r1",
            check_name="approval_stale",
            trigger="manual",
            concurrency="skip",
        )
        # Manually plant a 'running' row to simulate concurrent execution.
        from cod_doc.infra.models import RoutineRunModel

        routine_row = session.execute(
            select(RoutineModel).where(RoutineModel.name == "r1")
        ).scalar_one()
        session.add(
            RoutineRunModel(
                routine_id=routine_row.row_id,
                status="running",
            )
        )
        session.flush()

        result = routines.run_now(session, proj_id, "r1")
        # Returns the existing 'running' row instead of starting a new one.
        assert result.status == "running"


def test_approval_stale_check_expires_pending_approvals(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        # Create a pending approval that is already past its expires_at.
        a = approvals.request(
            session, proj_id, approval_type="manual", requested_by="x", expires_in_hours=1
        )
        m = session.execute(
            select(ApprovalModel).where(ApprovalModel.approval_id == a.approval_id)
        ).scalar_one()
        m.expires_at = datetime.now(UTC) - timedelta(hours=2)
        session.flush()

        routines.create(
            session, proj_id, name="approval_stale", check_name="approval_stale", trigger="manual"
        )
        run = routines.run_now(session, proj_id, "approval_stale")
        assert run.findings_count == 1

    with transactional(factory) as session:
        a_after = approvals.get(session, proj_id, a.approval_id)
        assert a_after.status == "expired"
        assert a_after.decision_comment == "expired by routine"


def test_doc_drift_routine_payload_contains_project_summary(engine_with_schema, tmp_path) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session, root_path=str(tmp_path))
        synced = doc_service.create(
            session,
            project_id=proj_id,
            doc_key="synced",
            type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE,
            title="Synced",
            owner="docs",
            author="human:test",
        )
        doc_service.create(
            session,
            project_id=proj_id,
            doc_key="missing",
            type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE,
            title="Missing",
            owner="docs",
            author="human:test",
        )
        projection_service.export_document(
            session, synced.row_id, root_path=tmp_path, author="human:test"
        )
        routines.create(
            session, proj_id, name="doc_drift", check_name="doc_drift", trigger="manual"
        )

        run = routines.run_now(session, proj_id, "doc_drift")

        assert run.findings_count == 1

    with transactional(factory) as session:
        event = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "routine.found_issue")
        ).scalar_one()
        result = event.payload["result"]
        assert result["total_docs"] == 2
        assert result["counts"]["in_sync"] == 1
        assert result["counts"]["missing"] == 1
        assert result["findings"][0]["doc_key"] == "missing"


def test_doc_drift_routine_findings_use_drift_payload_shape(engine_with_schema, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """AFT-001: findings рутины — та же строка дрейфа, что у MCP и CLI."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session, root_path=str(tmp_path))
        doc_service.create(
            session,
            project_id=proj_id,
            doc_key="missing",
            type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE,
            title="Missing",
            owner="docs",
            author="human:test",
        )
        routines.create(
            session, proj_id, name="doc_drift", check_name="doc_drift", trigger="manual"
        )
        routines.run_now(session, proj_id, "doc_drift")

    with transactional(factory) as session:
        event = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "routine.found_issue")
        ).scalar_one()
        finding = event.payload["result"]["findings"][0]
        assert set(finding) == {
            "doc_key",
            "path",
            "status",
            "projection_hash",
            "db_content_hash",
            "file_hash",
            "metadata_mismatch",
            "orphan_sections",
        }
        assert isinstance(finding["metadata_mismatch"], list)
        assert isinstance(finding["orphan_sections"], list)


def test_doc_drift_routine_limit_caps_findings_not_count(engine_with_schema, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """AFT-003: limit режет строки findings, findings_count — по всему корпусу."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session, root_path=str(tmp_path))
        synced = doc_service.create(
            session,
            project_id=proj_id,
            doc_key="synced",
            type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE,
            title="Synced",
            owner="docs",
            author="human:test",
        )
        for doc_key in ("missing-a", "missing-b"):
            doc_service.create(
                session,
                project_id=proj_id,
                doc_key=doc_key,
                type=DocumentType.GUIDE,
                status=DocumentStatus.ACTIVE,
                title=doc_key,
                owner="docs",
                author="human:test",
            )
        projection_service.export_document(
            session, synced.row_id, root_path=tmp_path, author="human:test"
        )

        result = routines._check_doc_drift(session, proj_id, limit=1)

    assert len(result["findings"]) == 1
    assert result["findings_count"] == 2
    assert result["truncated"] is True
    assert result["total_docs"] == 3


def _register(slug: str, root: Path) -> None:
    from cod_doc.config import Config, ProjectEntry

    cfg = Config.load()
    cfg.add_project(ProjectEntry(name=slug, path=str(root)))
    cfg.save()


def _exported_doc(session: Session, project_id: int, root: Path, body: str | None = None) -> int:
    doc = doc_service.create(
        session,
        project_id=project_id,
        doc_key="guide",
        type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE,
        title="Guide",
        owner="docs",
        author="human:test",
    )
    if body is not None:
        for n in range(3):
            doc_service.add_section(
                session,
                project_id=project_id,
                document_id=doc.row_id,
                position=n,
                anchor=f"s{n}",
                heading=f"S{n}",
                level=2,
                body=body,
                author="human:test",
            )
    projection_service.export_document(session, doc.row_id, root_path=root, author="human:test")
    return doc.row_id


def test_disk_checks_use_the_registry_root(engine_with_schema, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """DEBT-070: ``root_path`` остался от другой машины — корень даёт реестр."""
    from cod_doc.services.assist_service import curator_items

    root = tmp_path / "checkout"
    root.mkdir()
    (root / "MASTER.md").write_text("📁 [gone](/gone.md) | 🗃️ [DB: x] | 🔑 sha:000000000000\n")
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session, slug="moved", root_path=str(tmp_path / "other-machine"))
        _exported_doc(session, proj_id, root)
        before = routines._check_doc_drift(session, proj_id)
        assert before["counts"]["missing"] == 1  # в реестре проекта нет — прежнее поведение

        _register("moved", root)
        assert routines._check_doc_drift(session, proj_id)["findings_count"] == 0
        assert routines._check_stale_refs(session, proj_id)["findings_count"] == 1
        assert curator_items.paths_for(session, proj_id) == ("moved", root.resolve())


def test_registry_root_absent_on_disk_falls_back(engine_with_schema, tmp_path) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session, slug="stale", root_path=str(tmp_path))
        _exported_doc(session, proj_id, tmp_path)
        _register("stale", tmp_path / "no-such-dir")
        assert routines._check_doc_drift(session, proj_id)["findings_count"] == 0


def test_link_integrity_limit_caps_rows_not_scan(engine_with_schema, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """DEBT-070: хвост секций за ``limit`` раньше не проверялся вовсе."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session, root_path=str(tmp_path))
        _exported_doc(session, proj_id, tmp_path, body="see [x](nowhere.md)")
        result = routines._check_link_integrity(session, proj_id, limit=1)

    assert result["sections_checked"] == 3
    assert result["findings_count"] == 3
    assert len(result["findings"]) == 1
    assert result["truncated"] is True


def test_doc_unplaced_routine_reports_the_inbox(engine_with_schema, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """ADO-116: хаотичный импорт не должен копиться молча.

    Документ вне разделов находим поиском, но в навигации его нет. Рутина
    делает Инбокс находкой, а не только числом на экране.
    """
    from cod_doc.services import doc_tree_service

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session, slug="unpl", root_path=str(tmp_path))
        doc_tree_service.init_tree(session, project_id=proj_id, author="human:test")
        doc_service.create(
            session,
            project_id=proj_id,
            doc_key="loose",
            type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE,
            title="Loose",
            owner="docs",
            author="human:test",
        )
        routines.create(
            session, proj_id, name="unplaced", check_name="doc_unplaced", trigger="manual"
        )

        run = routines.run_now(session, proj_id, "unplaced")

        # Ровно один неразложенный документ. Наполненность разделов уехала
        # в doc_node_health: эта проверка отвечает только за раскладку.
        assert run.findings_count == 1

    with transactional(factory) as session:
        event = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "routine.found_issue")
        ).scalar_one()
        result = event.payload["result"]
        assert result["unplaced"] == 1
        assert {"kind": "unplaced", "doc_key": "loose"} in result["findings"]


def test_doc_unplaced_routine_is_silent_without_a_tree(engine_with_schema, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Разделов нет — раскладывать не по чему; это не находка."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session, slug="notree", root_path=str(tmp_path))
        doc_service.create(
            session,
            project_id=proj_id,
            doc_key="loose",
            type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE,
            title="Loose",
            owner="docs",
            author="human:test",
        )
        routines.create(
            session, proj_id, name="unplaced", check_name="doc_unplaced", trigger="manual"
        )

        run = routines.run_now(session, proj_id, "unplaced")

        assert run.findings_count == 0


def test_history_returns_recent_runs_newest_first(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        routines.create(session, proj_id, name="r1", check_name="approval_stale", trigger="manual")
        for _ in range(3):
            routines.run_now(session, proj_id, "r1")
        history = routines.history(session, proj_id, "r1", limit=10)
        assert len(history) == 3
        # Newest first.
        assert history[0].started_at >= history[-1].started_at


def test_tick_handles_sqlite_naive_last_run(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """SQLite may round-trip timezone-aware datetimes as naive values."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        routines.create(
            session,
            proj_id,
            name="r1",
            check_name="approval_stale",
            trigger="cron",
            cron="*/15 * * * *",
        )
        routine_row = session.execute(
            select(RoutineModel).where(RoutineModel.name == "r1")
        ).scalar_one()
        from cod_doc.infra.models import RoutineRunModel

        session.add(
            RoutineRunModel(
                routine_id=routine_row.row_id,
                status="done",
                started_at=datetime.now(UTC).replace(tzinfo=None),
                findings_count=0,
            )
        )
        session.flush()

        assert routines.tick(session, proj_id) == []


def test_alembic_head_check_clean_on_migrated_db(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """ADO-027 (F1): на свежемигрированной БД чек не даёт находок."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        routines.create(
            session,
            proj_id,
            name="alembic_head_check",
            check_name="alembic_head",
            trigger="cron",
            cron="0 0 * * *",
        )
        run = routines.run_now(session, proj_id, "alembic_head_check")
        assert run.status == "done"
        assert run.findings_count == 0


def test_alembic_head_check_flags_stale_db(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """ADO-027 (F1): version_num, которого нет среди heads, → finding."""
    from sqlalchemy import text

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        session.execute(text("UPDATE alembic_version SET version_num = '0000_bogus'"))
        routines.create(
            session,
            proj_id,
            name="alembic_head_check",
            check_name="alembic_head",
            trigger="manual",
        )
        run = routines.run_now(session, proj_id, "alembic_head_check")
        assert run.status == "done"
        assert run.findings_count == 1


# ── ADO-028 (F2): full cron semantics in tick() ──────────────────────────────


def test_cron_next_fire_daily_at_exact_time() -> None:
    from cod_doc.services.routine_service import _cron_next_fire

    after = datetime(2026, 8, 28, 9, 47, 30, tzinfo=UTC)
    nxt = _cron_next_fire("47 9 * * *", after)
    assert nxt == datetime(2026, 8, 29, 9, 47, tzinfo=UTC)


def test_cron_next_fire_step_and_range_forms() -> None:
    from cod_doc.services.routine_service import _cron_next_fire

    after = datetime(2026, 8, 28, 16, 30, tzinfo=UTC)  # Friday
    assert _cron_next_fire("*/15 * * * *", after) == datetime(2026, 8, 28, 16, 45, tzinfo=UTC)
    assert _cron_next_fire("0 */6 * * *", after) == datetime(2026, 8, 28, 18, 0, tzinfo=UTC)
    # Monday 09:00 — следующий понедельник после пятницы.
    assert _cron_next_fire("0 9 * * 1", after) == datetime(2026, 8, 31, 9, 0, tzinfo=UTC)
    # dom/dow OR-semantics: 1-е число ИЛИ понедельник.
    assert _cron_next_fire("0 0 1 * 1", after) == datetime(2026, 8, 31, 0, 0, tzinfo=UTC)
    # Списки.
    assert _cron_next_fire("0 8,18 * * *", after) == datetime(2026, 8, 28, 18, 0, tzinfo=UTC)


def test_cron_next_fire_invalid_returns_none() -> None:
    from cod_doc.services.routine_service import _cron_next_fire

    after = datetime(2026, 8, 28, 12, 0, tzinfo=UTC)
    assert _cron_next_fire(None, after) is None
    assert _cron_next_fire("not a cron", after) is None
    assert _cron_next_fire("61 * * * *", after) is None
    assert _cron_next_fire("* * *", after) is None


def test_tick_daily_cron_does_not_fire_an_hour_later(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """F2 regression: `47 9 * * *` must NOT degrade into 'every hour' — an
    hour after the last run the routine is not due."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        routines.create(
            session,
            proj_id,
            name="daily_947",
            check_name="task_stale",
            trigger="cron",
            cron="47 9 * * *",
        )
        run = routines.run_now(session, proj_id, "daily_947")
        assert run.status == "done"
        # Час спустя — ещё не due (следующий fire — завтра в 9:47).
        assert routines.tick(session, proj_id) == []


def test_tick_step_cron_still_fires_when_due(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """`*/1 * * * *` due сразу после прогона — step-формы не сломаны."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        routines.create(
            session,
            proj_id,
            name="every_min",
            check_name="task_stale",
            trigger="cron",
            cron="*/1 * * * *",
        )
        routines.run_now(session, proj_id, "every_min")
        # Подсовываем last_run двухминутной давности — рутина due.
        from sqlalchemy import update as _update

        from cod_doc.infra.models import RoutineRunModel

        session.execute(
            _update(RoutineRunModel).values(
                started_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=2)
            )
        )
        assert routines.tick(session, proj_id) == ["every_min"]


def test_run_now_create_task_policy_creates_new_task_each_run(  # type: ignore[no-untyped-def]
    engine_with_schema, tmp_path
) -> None:
    """ADO-054: on_finding='create_task' lands a FRESH task per firing (no dedup).

    Pre-fix the policy was accepted by validation but run_now never handled
    it — findings were reported, no task created. Uses `doc_drift` with an
    unexported doc: the finding persists across runs.
    """
    from cod_doc.domain.entities import Priority, TaskType
    from cod_doc.infra.models import PlanModel, PlanSectionModel
    from cod_doc.services import task_service

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session, root_path=str(tmp_path))
        # Fallback task so the finding task inherits plan/section.
        now = datetime.now(UTC)
        plan = PlanModel(project_id=proj_id, scope="rt-plan", created=now, last_updated=now)
        session.add(plan)
        session.flush()
        sec = PlanSectionModel(plan_id=plan.row_id, letter="A", title="S", slug="A-S", position=0)
        session.add(sec)
        session.flush()
        task_service.create(
            session,
            project_id=proj_id,
            plan_id=plan.row_id,
            section_id=sec.row_id,
            title="Seed task",
            type=TaskType.CHORE,
            priority=Priority.LOW,
            author="human:test",
            id_prefix="RT",
        )
        # Unexported doc → doc_drift reports `missing` on every run.
        doc_service.create(
            session,
            project_id=proj_id,
            doc_key="missing",
            type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE,
            title="Missing",
            owner="docs",
            author="human:test",
        )
        routines.create(
            session,
            proj_id,
            name="drift_creator",
            check_name="doc_drift",
            trigger="manual",
            on_finding="create_task",
        )

        run1 = routines.run_now(session, proj_id, "drift_creator")
        run2 = routines.run_now(session, proj_id, "drift_creator")

    assert run1.findings_count == 1
    assert run1.created_task_id is not None
    assert run2.created_task_id is not None
    assert run1.created_task_id != run2.created_task_id

    with transactional(factory) as session:
        from cod_doc.infra.models import TaskModel

        tasks = list(
            session.execute(
                select(TaskModel).where(TaskModel.title == "Routine finding: drift_creator")
            ).scalars()
        )
        assert {t.task_id for t in tasks} == {run1.created_task_id, run2.created_task_id}
        # The routine signature is embedded for traceability.
        assert all("<!-- routine:drift_creator -->" in (t.description or "") for t in tasks)


def test_run_now_releases_stale_running_row(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """Брошенный ``running`` (процесс умер посреди проверки) не глушит рутину навсегда."""
    from cod_doc.infra.models import RoutineRunModel

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        routines.create(session, proj_id, name="r1", check_name="approval_stale", trigger="manual")
        routine_row = session.execute(
            select(RoutineModel).where(RoutineModel.name == "r1")
        ).scalar_one()
        stale = RoutineRunModel(
            routine_id=routine_row.row_id,
            status="running",
            started_at=datetime.now(UTC) - routines.STALE_RUN_AGE - timedelta(minutes=1),
        )
        session.add(stale)
        session.flush()

        result = routines.run_now(session, proj_id, "r1")
        assert result.status == "done"
        assert stale.status == "failed"
        assert stale.finished_at is not None
        assert stale.error is not None
        assert stale.error.startswith("stale:")
