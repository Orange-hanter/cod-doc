"""Routine + RoutineRun — cron-style health checks (PCA-210, proposal 07).

Each routine is a parametrised invocation of a check function (defined
in :mod:`cod_doc.services.routine_catalog`). Each invocation produces a
``routine_run`` row and, optionally, an ``activity_event`` and/or a new
task (per ``on_finding`` policy).
"""

from __future__ import annotations

from datetime import datetime  # noqa: TC003

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from cod_doc.domain.entities import (
    OnFinding,
    RoutineCatchUp,
    RoutineConcurrency,
    RoutineRunStatus,
    RoutineTrigger,
)
from cod_doc.domain.ids import ProjectId

from .base import Base, SyncUidMixin, _utcnow
from .types import StrEnumType


class RoutineModel(SyncUidMixin, Base):
    """A scheduled or manually-triggered check.

    Triggers: 'cron' | 'manual' | 'event'.
    on_finding: 'create_task' | 'update_existing_task' | 'comment_only'.
    concurrency: 'skip' | 'queue' | 'parallel'.
    catch_up: 'skip' | 'run_latest' | 'run_all'.
    """

    __tablename__ = "routine"
    __table_args__ = (
        UniqueConstraint("project_id", "name", name="uq_routine_project_name"),
        Index("ix_routine_enabled", "enabled"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[ProjectId] = mapped_column(
        Integer, ForeignKey("project.row_id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    trigger: Mapped[RoutineTrigger] = mapped_column(
        StrEnumType(RoutineTrigger, 16), nullable=False, default=RoutineTrigger.CRON
    )
    cron: Mapped[str | None] = mapped_column(String(64))
    check_name: Mapped[str] = mapped_column(String(64), nullable=False)
    check_args: Mapped[dict[str, object]] = mapped_column(
        JSON, nullable=False, default=dict, server_default=text("'{}'")
    )
    on_finding: Mapped[OnFinding] = mapped_column(
        StrEnumType(OnFinding, 32), nullable=False, default=OnFinding.COMMENT_ONLY
    )
    concurrency: Mapped[RoutineConcurrency] = mapped_column(
        StrEnumType(RoutineConcurrency, 8), nullable=False, default=RoutineConcurrency.SKIP
    )
    catch_up: Mapped[RoutineCatchUp] = mapped_column(
        StrEnumType(RoutineCatchUp, 16), nullable=False, default=RoutineCatchUp.RUN_LATEST
    )
    created: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )


class RoutineRunModel(Base):
    """One invocation of a routine.

    status: 'running' | 'done' | 'failed' | 'skipped'.
    """

    __tablename__ = "routine_run"
    __table_args__ = (
        Index("ix_routine_run_routine_started", "routine_id", "started_at"),
        Index("ix_routine_run_status", "status"),
    )

    row_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    routine_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("routine.row_id", ondelete="CASCADE"), nullable=False
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_utcnow
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[RoutineRunStatus] = mapped_column(
        StrEnumType(RoutineRunStatus, 16), nullable=False, default=RoutineRunStatus.RUNNING
    )
    findings_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_task_id: Mapped[str | None] = mapped_column(String(32))
    error: Mapped[str | None] = mapped_column(Text)
    run_id: Mapped[str | None] = mapped_column(String(36))
