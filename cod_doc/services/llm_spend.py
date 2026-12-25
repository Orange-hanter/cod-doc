"""Суточный расход LLM: запись и остатки лимитов (RFC 37 §15.3, ASI-003).

Лимиты приходят аргументами; ролей и значений по умолчанию сервис не знает,
ошибок ассистента не бросает — перевод остатка в ошибку делает вызывающий.
Граница суток — UTC.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Final, Literal

from sqlalchemy import func, select

from cod_doc.infra.db import transactional
from cod_doc.infra.models import LlmSpendModel

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.dialects.postgresql import Insert as PgInsert
    from sqlalchemy.dialects.sqlite import Insert as SqliteInsert
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

Bucket = Literal["assist", "curator"]
BUCKETS: Final = frozenset({"assist", "curator"})
Scope = Literal["member", "project"]

_KEY: Final = ["project_id", "bucket", "day", "actor"]


@dataclass(frozen=True, slots=True)
class Usage:
    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0

    @property
    def tokens(self) -> int:
        return self.tokens_in + self.tokens_out


@dataclass(frozen=True, slots=True)
class BudgetLeft:
    project: int | None  # None — лимита нет
    member: int | None
    resets_at: datetime  # следующая полночь UTC, tz-aware

    @property
    def exhausted_scope(self) -> Scope | None:
        return self.scope_below(1)

    @property
    def left(self) -> int | None:
        """Минимум из заданных остатков; None — ни один лимит не задан."""
        known = [v for v in (self.project, self.member) if v is not None]
        return min(known) if known else None

    def scope_below(self, reserve: int) -> Scope | None:
        """Область, где остаток меньше ``reserve`` (участник проверяется первым)."""
        if self.member is not None and self.member < reserve:
            return "member"
        if self.project is not None and self.project < reserve:
            return "project"
        return None


def _aware(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        raise ValueError("now must be tz-aware")
    return now.astimezone(UTC)


def utc_day(now: datetime | None = None) -> date:
    return _aware(now).date()


def _insert(dialect_name: str) -> PgInsert | SqliteInsert:
    if dialect_name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        return pg_insert(LlmSpendModel)
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    return sqlite_insert(LlmSpendModel)


def upsert_statement(dialect_name: str, **values: object) -> PgInsert | SqliteInsert:
    """``INSERT … ON CONFLICT DO UPDATE``, наращивающий счётчики (SQLite или PostgreSQL)."""
    stmt = _insert(dialect_name).values(**values)
    return stmt.on_conflict_do_update(
        index_elements=_KEY,
        set_={
            "calls": LlmSpendModel.calls + stmt.excluded.calls,
            "tokens_in": LlmSpendModel.tokens_in + stmt.excluded.tokens_in,
            "tokens_out": LlmSpendModel.tokens_out + stmt.excluded.tokens_out,
        },
    )


def record(
    session: Session,
    project_id: ProjectId,
    *,
    bucket: Bucket,
    actor: str,
    tokens_in: int,
    tokens_out: int,
    calls: int = 1,
    now: datetime | None = None,
) -> None:
    """Прибавить расход одним upsert в транзакции вызывающего, без коммита.

    Чтения перед записью нет: два процесса (веб и демон MCP) пишут в один файл.
    Откат транзакции вызывающего теряет и запись расхода. Мимо unit of work:
    таблица ``local``, ``sync_capture`` её не захватывает.
    """
    if bucket not in BUCKETS:
        raise ValueError(f"unknown bucket: {bucket!r}")
    if tokens_in < 0 or tokens_out < 0 or calls < 0:
        raise ValueError("calls and tokens must be non-negative")
    session.execute(
        upsert_statement(
            session.get_bind().dialect.name,
            project_id=project_id,
            bucket=bucket,
            day=utc_day(now),
            actor=actor,
            calls=calls,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
        )
    )


def usage(
    session: Session,
    project_id: ProjectId,
    *,
    bucket: Bucket,
    actor: str | None = None,
    day: date | None = None,
) -> Usage:
    q = select(
        func.coalesce(func.sum(LlmSpendModel.calls), 0),
        func.coalesce(func.sum(LlmSpendModel.tokens_in), 0),
        func.coalesce(func.sum(LlmSpendModel.tokens_out), 0),
    ).where(
        LlmSpendModel.project_id == project_id,
        LlmSpendModel.bucket == bucket,
        LlmSpendModel.day == (day or utc_day()),
    )
    if actor is not None:
        q = q.where(LlmSpendModel.actor == actor)
    calls, tin, tout = session.execute(q).one()
    return Usage(int(calls), int(tin), int(tout))


@dataclass(frozen=True, slots=True)
class SpendDay:
    day: date  # сутки UTC
    bucket: str
    usage: Usage


@dataclass(frozen=True, slots=True)
class ActorSpend:
    actor: str
    usage: Usage


_SUMS: Final = (
    func.sum(LlmSpendModel.calls),
    func.sum(LlmSpendModel.tokens_in),
    func.sum(LlmSpendModel.tokens_out),
)


def daily_summary(
    session: Session, project_id: ProjectId, *, days: int = 14, now: datetime | None = None
) -> list[SpendDay]:
    """Расход по суткам и корзинам за ``days`` суток UTC по сегодня включительно; новые первыми."""
    since = utc_day(now) - timedelta(days=days - 1)
    rows = session.execute(
        select(LlmSpendModel.day, LlmSpendModel.bucket, *_SUMS)
        .where(LlmSpendModel.project_id == project_id, LlmSpendModel.day >= since)
        .group_by(LlmSpendModel.day, LlmSpendModel.bucket)
        .order_by(LlmSpendModel.day.desc(), LlmSpendModel.bucket)
    ).all()
    return [SpendDay(d, b, Usage(int(c), int(i), int(o))) for d, b, c, i, o in rows]


def by_actor(
    session: Session, project_id: ProjectId, *, bucket: Bucket, day: date
) -> list[ActorSpend]:
    """Расход корзины за сутки по участникам; больше токенов — выше."""
    tokens = func.sum(LlmSpendModel.tokens_in + LlmSpendModel.tokens_out)
    rows = session.execute(
        select(LlmSpendModel.actor, *_SUMS)
        .where(
            LlmSpendModel.project_id == project_id,
            LlmSpendModel.bucket == bucket,
            LlmSpendModel.day == day,
        )
        .group_by(LlmSpendModel.actor)
        .order_by(tokens.desc(), LlmSpendModel.actor)
    ).all()
    return [ActorSpend(a, Usage(int(c), int(i), int(o))) for a, c, i, o in rows]


def check(
    session: Session,
    project_id: ProjectId,
    *,
    bucket: Bucket,
    actor: str,
    project_day: int | None,
    member_day: int | None,
    now: datetime | None = None,
) -> BudgetLeft:
    """Остатки на сегодня; только читает. ``None`` в лимите — без ограничения."""
    moment = _aware(now)
    day = moment.date()

    def left(limit: int | None, who: str | None) -> int | None:
        if limit is None:
            return None
        used = usage(session, project_id, bucket=bucket, actor=who, day=day).tokens
        return max(0, limit - used)

    resets = datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1)
    return BudgetLeft(left(project_day, None), left(member_day, actor), resets)


def recorder(
    session_factory: sessionmaker[Session], project_id: ProjectId, *, bucket: Bucket, actor: str
) -> Callable[[Usage], None]:
    """Функция записи расхода в собственной короткой транзакции с коммитом.

    Расход переживает откат шага вызывающего. Звать можно только когда у
    вызывающего нет открытой пишущей транзакции на том же файле SQLite
    (иначе ``database is locked``).
    """

    def _record(u: Usage) -> None:
        with transactional(session_factory) as s:
            record(
                s,
                project_id,
                bucket=bucket,
                actor=actor,
                tokens_in=u.tokens_in,
                tokens_out=u.tokens_out,
                calls=max(u.calls, 1),
            )

    return _record
