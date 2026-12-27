"""ActivityEmitter + query functions — unified audit timeline (PCA-111, proposal 09).

All MCP write-tools call ``emit(session, project_id, kind, …)`` inside the
same transaction as their mutation. Because SQLite is single-writer, this is
safe without an outbox pattern.

Canonical ``kind`` values (partial list — see proposal 09 / PCA-912):
    task.created / task.status_changed / task.completed / task.blocker_added /
    task.blocker_cleared / task.dependency_removed / task.checked_out / task.released
    doc.created / doc.updated / doc.renamed / doc.deleted / doc.status_changed /
    doc.section_added / doc.section_updated
    task_doc.created / task_doc.updated / task_doc.reverted
    adr.created / adr.updated / adr.deprecated / adr.superseded / adr.diagram_added /
    adr.task_linked
    story.created / story.status_changed / story.criterion_added /
    story.criterion_met / story.linked
    comment.created / comment.status_changed / comment.deleted
    scenario.created / scenario.updated / scenario.retired /
    scenario.steps_set / scenario.linked / scenario.unlinked / scenario.exported
    scenario.confirmed / scenario.run_started / scenario.run_recorded /
    scenario.run_finished
    question.created / question.updated / question.resolved / question.dropped /
    question.reopened / question.option_added / question.option_updated /
    question.option_removed / question.linked / question.unlinked
    approval.requested / approval.resolved / approval.cancelled
    commit_link.imported
    repo_index.scanned
    agent.started / agent.thinking / agent.tool_call / agent.tool_result /
    agent.message / agent.error / agent.blocked / agent.stopped
      — шаги встроенного оркестратора (ADO-115). Пишутся ТОЛЬКО внутри
      прогона, через `run_context.record_step`, и всегда несут `run_id`
      и `scope_kind='run'`. Прежняя тройка `run.started / run.finished /
      run.failed` числилась здесь, но не эмитилась ниоткуда.

Public API
----------
- ``emit(session, project_id, kind, …)`` — insert one event row
- ``emit_for_write(session, project_id, kind, author, …)`` — insert one event row
  for a write mutation, deriving ``actor_kind`` from ``author``.
- ``write_revision_and_emit_event(session, …)`` — append a revision and emit an
  activity event atomically in the current transaction.
- ``list_events(session, project_id, …)`` → paginated event list
- ``summarize(session, project_id, …)`` → GROUP BY aggregate over events
- ``events_for_run(session, project_id, run_id)`` → list for one run
  (ADR-012: run_id несут только мутации встроенного оркестратора;
  единственный вызывающий — web-консоль ``/p/{slug}/run``)
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypedDict

from sqlalchemy import String, func, select

from cod_doc.domain.entities import actor_kind_for_author
from cod_doc.infra.models import ActivityEventModel
from cod_doc.infra.sync_capture import set_author
from cod_doc.services import request_identity
from cod_doc.services import revision_service as rev
from cod_doc.services.run_id import get_current_run_id

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy import Label
    from sqlalchemy.orm import InstrumentedAttribute, Session

    from cod_doc.domain.entities import EntityKind, Revision
    from cod_doc.domain.ids import ProjectId


class ActivityEventPayload(TypedDict):
    """Событие в JSON; ``payload`` у каждого ``kind`` свой."""

    id: str
    ts: str | None
    actor_kind: str
    actor_id: str | None
    run_id: str | None
    kind: str
    scope_kind: str | None
    scope_id: str | None
    payload: dict[str, object]
    summary: str | None


class ActivityPagePayload(TypedDict):
    items: list[ActivityEventPayload]
    total: int
    limit: int
    offset: int


class _ActivityDimensions(TypedDict, total=False):
    day: str
    actor_kind: str
    kind: str
    scope_kind: str | None


class ActivitySummaryPayload(_ActivityDimensions):
    """Строка ``summarize``: заполнены только ключи из ``group_by``, в его порядке."""

    n: int


class RevisionAnnotatedPayload(TypedDict):
    """``payload`` события ``revision.annotated``: пишет куратор, читает лента ревизий."""

    revision_id: str
    summary: str
    questions: list[str]


def _uuid7() -> str:
    """Generate a UUIDv7 (RFC 9562 §5.7) — time-sortable.

    Layout (128 bits total):
      unix_ts_ms (48) | ver=7 (4) | rand_a (12) | var=10 (2) | rand_b (62)

    Sortable by creation time without relying on database row_id.
    """
    ts_ms = int(time.time() * 1000) & ((1 << 48) - 1)
    rand = int.from_bytes(os.urandom(10), "big")  # 80 random bits
    rand_a = (rand >> 64) & 0xFFF  # 12 bits
    rand_b = rand & ((1 << 62) - 1)  # 62 bits

    val = (ts_ms << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    hex_str = f"{val:032x}"
    return f"{hex_str[0:8]}-{hex_str[8:12]}-{hex_str[12:16]}-{hex_str[16:20]}-{hex_str[20:32]}"


def _make_id() -> str:
    """Generate a UUIDv7-formatted, time-sortable event ID (PCA-915)."""
    return _uuid7()


def emit(
    session: Session,
    project_id: ProjectId,
    kind: str,
    *,
    actor_kind: str = "system",
    actor_id: str | None = None,
    run_id: str | None = None,
    scope_kind: str | None = None,
    scope_id: str | None = None,
    payload: Mapping[str, object] | None = None,
    summary: str | None = None,
    ts: datetime | None = None,
    preauthorized: bool = False,
) -> ActivityEventModel:
    """Insert a single activity event in the current session/transaction.

    ``actor_kind`` — значение из :class:`domain.entities.ActorKind`;
    выводить его из строки-автора нужно через
    :func:`domain.entities.actor_kind_for_author`, а не собственной
    эвристикой (ADR-012).

    ``run_id`` берётся из активного contextvar'а (его ставит ``run_scope``
    встроенного оркестратора). Для мутаций через MCP / CLI / REST скоуп
    не открывается, поэтому колонка остаётся NULL — это ожидаемое
    состояние, а не пропущенная запись (ADR-012).

    ``preauthorized`` — поблажка общего ``check_write`` для записи, право на
    которую уже проверено на уровне объекта: только путь «ответ на вопрос»
    ставит её после :func:`request_identity.check_question_answer`. Из чужого
    кода не ставить. Поблажка снимает только требование к роли: сверка
    ``author`` с владельцем токена (:func:`request_identity.check_author`)
    проходит всегда.
    """
    # RFC 29 §3.8 (CLO-036): удалённый владелец токена пишет только своим
    # author'ом и с ролью не ниже writer; локально (привязки нет) — no-op.
    if preauthorized:
        request_identity.check_author(actor_id)
    else:
        request_identity.check_write(actor_id)
    if actor_id:
        # RFC 29 §10.3 (CLO-006): каждый write-путь проходит здесь (ADO-040) —
        # отсюда захват берёт автора операций ``sync_op``.
        set_author(session, actor_id)
    event = ActivityEventModel(
        id=_make_id(),
        project_id=project_id,
        ts=ts or datetime.now(UTC),
        actor_kind=actor_kind,
        actor_id=actor_id,
        run_id=run_id if run_id is not None else get_current_run_id(),
        kind=kind,
        scope_kind=scope_kind,
        scope_id=scope_id,
        payload=dict(payload or {}),
        summary=summary,
    )
    session.add(event)
    return event


def _actor_kind_for_author(author: str) -> str:
    """Тонкий ре-экспорт :func:`domain.entities.actor_kind_for_author`.

    ADR-012: сам вывод живёт в ``domain/``, потому что его зовут и
    ``services/``, и ``mcp/`` — общий код едет вниз. Эта обёртка
    сохранена ради существующих вызывающих внутри модуля и тестов.
    """
    return str(actor_kind_for_author(author))


def emit_for_write(
    session: Session,
    project_id: ProjectId,
    kind: str,
    author: str,
    *,
    scope_kind: str | None = None,
    scope_id: str | None = None,
    payload: Mapping[str, object] | None = None,
    summary: str | None = None,
    preauthorized: bool = False,
) -> ActivityEventModel:
    """Emit an activity event for a write mutation.

    Derives ``actor_kind`` from ``author`` via :func:`_actor_kind_for_author`.
    Errors are **not** swallowed: call this inside the same transaction as the
    mutation so the audit row is atomic with the write (proposal 09 / PCA-912).
    """
    return emit(
        session,
        project_id,
        kind,
        actor_kind=_actor_kind_for_author(author),
        actor_id=author,
        scope_kind=scope_kind,
        scope_id=scope_id,
        payload=payload,
        summary=summary,
        preauthorized=preauthorized,
    )


def write_revision_and_emit_event(
    session: Session,
    *,
    project_id: ProjectId,
    entity_kind: EntityKind,
    entity_id: int,
    author: str,
    diff: str,
    reason: str | None,
    commit_sha: str | None = None,
    expected_parent_revision_id: str | object | None = rev.NO_PARENT_CHECK,
    activity_kind: str,
    activity_scope_kind: str | None = None,
    activity_scope_id: str | None = None,
    activity_payload: Mapping[str, object] | None = None,
    activity_summary: str | None = None,
    preauthorized: bool = False,
) -> tuple[Revision, ActivityEventModel]:
    """Append a revision and emit an activity event in one atomic unit.

    Both operations run inside the caller's transaction. The activity event
    uses ``actor_kind`` derived from ``author``. Errors from either operation
    are **not** swallowed (PCA-912).
    """
    revision = rev.write(
        session,
        project_id=project_id,
        entity_kind=entity_kind,
        entity_id=entity_id,
        author=author,
        diff=diff,
        reason=reason,
        commit_sha=commit_sha,
        expected_parent_revision_id=expected_parent_revision_id,
    )
    event = emit_for_write(
        session,
        project_id,
        activity_kind,
        author,
        scope_kind=activity_scope_kind,
        scope_id=activity_scope_id,
        payload=activity_payload,
        summary=activity_summary,
        preauthorized=preauthorized,
    )
    return revision, event


def list_events(
    session: Session,
    project_id: ProjectId,
    *,
    scope_kind: str | None = None,
    scope_id: str | None = None,
    kind: str | None = None,
    actor_kind: str | None = None,
    actor_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> ActivityPagePayload:
    """Paginated event list, newest first."""
    base = select(ActivityEventModel).where(ActivityEventModel.project_id == project_id)
    count_q = (
        select(func.count())
        .select_from(ActivityEventModel)
        .where(ActivityEventModel.project_id == project_id)
    )

    if scope_kind is not None:
        base = base.where(ActivityEventModel.scope_kind == scope_kind)
        count_q = count_q.where(ActivityEventModel.scope_kind == scope_kind)
    if scope_id is not None:
        base = base.where(ActivityEventModel.scope_id == scope_id)
        count_q = count_q.where(ActivityEventModel.scope_id == scope_id)
    if kind is not None:
        base = base.where(ActivityEventModel.kind == kind)
        count_q = count_q.where(ActivityEventModel.kind == kind)
    if actor_kind is not None:
        base = base.where(ActivityEventModel.actor_kind == actor_kind)
        count_q = count_q.where(ActivityEventModel.actor_kind == actor_kind)
    if actor_id is not None:
        base = base.where(ActivityEventModel.actor_id == actor_id)
        count_q = count_q.where(ActivityEventModel.actor_id == actor_id)
    if since is not None:
        base = base.where(ActivityEventModel.ts >= since)
        count_q = count_q.where(ActivityEventModel.ts >= since)
    if until is not None:
        base = base.where(ActivityEventModel.ts <= until)
        count_q = count_q.where(ActivityEventModel.ts <= until)

    total = int(session.execute(count_q).scalar_one() or 0)
    rows = list(
        session.execute(
            base.order_by(ActivityEventModel.ts.desc(), ActivityEventModel.row_id.desc())
            .limit(limit)
            .offset(offset)
        ).scalars()
    )

    return {
        "items": [_event_to_dict(e) for e in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


SUMMARY_GROUP_BY: tuple[str, ...] = ("day", "actor_kind", "kind", "scope_kind")

_SIMPLE_GROUP_COLUMNS: dict[str, InstrumentedAttribute[str] | InstrumentedAttribute[str | None]] = {
    "actor_kind": ActivityEventModel.actor_kind,
    "kind": ActivityEventModel.kind,
    "scope_kind": ActivityEventModel.scope_kind,
}


def summarize(
    session: Session,
    project_id: ProjectId,
    *,
    since: datetime,
    until: datetime | None = None,
    group_by: Sequence[str],
) -> list[ActivitySummaryPayload]:
    """Aggregate activity events with a single GROUP BY query (RFC 27 F9).

    Заменяет прямой SQL «события за N дней по дням и actor_kind»: один
    ``SELECT … GROUP BY`` вместо выгрузки событий и агрегации в Python.
    Фильтры совпадают с :func:`list_events` (``since``/``until``
    включительно), поэтому сумма ``n`` равна ``total`` за тот же период.
    """
    if (
        not group_by
        or len(set(group_by)) != len(group_by)
        or any(key not in SUMMARY_GROUP_BY for key in group_by)
    ):
        allowed = ", ".join(SUMMARY_GROUP_BY)
        raise ValueError(f"invalid group_by {list(group_by)!r}; допустимые ключи: {allowed}")

    columns: list[Label[str] | InstrumentedAttribute[str] | InstrumentedAttribute[str | None]] = []
    for key in group_by:
        if key == "day":
            columns.append(func.date(ActivityEventModel.ts, type_=String).label("day"))
        else:
            columns.append(_SIMPLE_GROUP_COLUMNS[key])

    stmt = (
        select(*columns, func.count().label("n"))
        .where(ActivityEventModel.project_id == project_id)
        .where(ActivityEventModel.ts >= since)
    )
    if until is not None:
        stmt = stmt.where(ActivityEventModel.ts <= until)
    stmt = stmt.group_by(*columns).order_by(*columns)

    result: list[ActivitySummaryPayload] = []
    for row in session.execute(stmt).mappings():
        item: _ActivityDimensions = {}
        for key in group_by:
            match key:
                case "day":
                    item["day"] = str(row[key])
                case "actor_kind":
                    item["actor_kind"] = row[key]
                case "kind":
                    item["kind"] = row[key]
                case "scope_kind":
                    item["scope_kind"] = row[key]
                case _:
                    raise ValueError(f"ключ группировки без колонки: {key!r}")
        result.append({**item, "n": int(row["n"])})
    return result


def events_for_run(
    session: Session,
    project_id: ProjectId,
    run_id: str,
    limit: int = 200,
) -> list[ActivityEventPayload]:
    """All activity events for a single agent run, oldest first."""
    rows = session.execute(
        select(ActivityEventModel)
        .where(
            ActivityEventModel.project_id == project_id,
            ActivityEventModel.run_id == run_id,
        )
        .order_by(ActivityEventModel.ts.asc(), ActivityEventModel.row_id.asc())
        .limit(limit)
    ).scalars()
    return [_event_to_dict(e) for e in rows]


def _event_to_dict(e: ActivityEventModel) -> ActivityEventPayload:
    return {
        "id": e.id,
        "ts": e.ts.isoformat(),
        "actor_kind": e.actor_kind,
        "actor_id": e.actor_id,
        "run_id": e.run_id,
        "kind": e.kind,
        "scope_kind": e.scope_kind,
        "scope_id": e.scope_id,
        "payload": e.payload,
        "summary": e.summary,
    }
