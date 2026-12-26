"""Строки ассистента: нумерация и доступ (RFC 37 §12, §13.3).

Единственный модуль ``assist_service``, которому разрешены ``session.add`` и
``session.delete``. Ничего не коммитит и не эмитит событий; проверок доступа нет.
"""

from __future__ import annotations

import re
from datetime import timedelta
from typing import TYPE_CHECKING

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from cod_doc.domain.entities import (
    AssistAccessLevel,
    AssistMessage,
    AssistMessageKind,
    AssistMessageRole,
    AssistMode,
    AssistPolicy,
    AssistRequesterRole,
    AssistSession,
    AssistSessionStatus,
    AssistStopped,
    AssistTargetKind,
    AssistTurn,
    AssistTurnStatus,
)
from cod_doc.infra.models import (
    AssistMessageModel,
    AssistPolicyModel,
    AssistSessionModel,
    AssistTurnModel,
    ProjectModel,
)
from cod_doc.infra.sql_helpers import ensure_outer_transaction, is_unique_violation

from .errors import AssistBusyError

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping
    from datetime import datetime

    from sqlalchemy.orm import Session

    from cod_doc.domain.entities import AssistPayload, ContextChip
    from cod_doc.domain.ids import ProjectId

_ID_RE = re.compile(r"^AS-(\d+)$")
_ID_WIDTH = 3
_ATTEMPTS = 2  # вставка и один повтор после гонки номера
_PROJECT_KIND = AssistTargetKind.PROJECT.value
#: Сессия project того же автора переиспользуется, если ею пользовались в этом окне.
PROJECT_SESSION_REUSE = timedelta(days=1)


def to_policy(m: AssistPolicyModel) -> AssistPolicy:
    return AssistPolicy(
        project_id=m.project_id,
        access_level=AssistAccessLevel(m.access_level),
        changed_by=m.changed_by,
        changed_at=m.changed_at,
        tokens_per_turn=m.tokens_per_turn,
        tokens_per_day=m.tokens_per_day,
        tokens_per_member_day=m.tokens_per_member_day,
    )


def upsert_policy(
    session: Session,
    project_id: ProjectId,
    *,
    values: Mapping[str, AssistAccessLevel | int | None],
    changed_by: str,
    now: datetime,
) -> AssistPolicyModel:
    """Строка политики проекта: обновить или создать; гонка на PK — один повтор как update."""
    for attempt in range(_ATTEMPTS):
        row = session.get(AssistPolicyModel, project_id)
        if row is not None:
            for key, value in values.items():
                setattr(row, key, value)
            row.changed_by = changed_by
            row.changed_at = now
            session.flush()
            return row
        ensure_outer_transaction(session)
        try:
            with session.begin_nested():
                row = AssistPolicyModel(
                    project_id=project_id, changed_by=changed_by, changed_at=now, **values
                )
                session.add(row)
                session.flush()
        except IntegrityError:
            if attempt == _ATTEMPTS - 1:
                raise
            continue
        return row
    raise AssertionError("unreachable")  # pragma: no cover


def request_cancel_active(session: Session, project_id: ProjectId) -> None:
    """``cancel_requested`` всем активным ходам сессий проекта."""
    session.execute(
        update(AssistTurnModel)
        .where(
            AssistTurnModel.status.in_(
                [AssistTurnStatus.QUEUED.value, AssistTurnStatus.RUNNING.value]
            ),
            AssistTurnModel.session_id.in_(
                select(AssistSessionModel.row_id).where(AssistSessionModel.project_id == project_id)
            ),
        )
        .values(cancel_requested=True)
        .execution_options(synchronize_session="fetch")
    )


def to_session(m: AssistSessionModel) -> AssistSession:
    return AssistSession(
        row_id=m.row_id,
        project_id=m.project_id,
        session_id=m.session_id,
        target_kind=AssistTargetKind(m.target_kind),
        target_ref=m.target_ref,
        target_uid=m.target_uid,
        lens=m.lens,
        status=AssistSessionStatus(m.status),
        author=m.author,
        title=m.title,
        summary=m.summary,
        context=list(m.context_json),
        tokens_in=m.tokens_in,
        tokens_out=m.tokens_out,
        created_at=m.created_at,
        updated_at=m.updated_at,
        closed_at=m.closed_at,
    )


def to_turn(m: AssistTurnModel) -> AssistTurn:
    return AssistTurn(
        row_id=m.row_id,
        session_id=m.session_id,
        turn_no=m.turn_no,
        mode=AssistMode(m.mode),
        status=AssistTurnStatus(m.status),
        stopped=AssistStopped(m.stopped) if m.stopped else None,
        requested_by=m.requested_by,
        spend_actor=m.spend_actor,
        requester_role=m.requester_role,
        protocol=m.protocol,
        model=m.model,
        lite_model=m.lite_model,
        steps=m.steps,
        llm_calls=m.llm_calls,
        tokens_in=m.tokens_in,
        tokens_out=m.tokens_out,
        invalid_actions=m.invalid_actions,
        repairs=m.repairs,
        cancel_requested=m.cancel_requested,
        error_code=m.error_code,
        error_detail=m.error_detail,
        run_id=m.run_id,
        created_at=m.created_at,
        started_at=m.started_at,
        heartbeat_at=m.heartbeat_at,
        finished_at=m.finished_at,
    )


def to_message(m: AssistMessageModel) -> AssistMessage:
    return AssistMessage(
        row_id=m.row_id,
        session_id=m.session_id,
        turn_id=m.turn_id,
        seq=m.seq,
        role=AssistMessageRole(m.role),
        kind=AssistMessageKind(m.kind),
        author=m.author,
        body=m.body,
        payload=m.payload_json,
        created_at=m.created_at,
    )


def session_by_id(
    session: Session, project_id: ProjectId, session_id: str
) -> AssistSessionModel | None:
    return session.scalars(
        select(AssistSessionModel).where(
            AssistSessionModel.project_id == project_id,
            AssistSessionModel.session_id == session_id,
        )
    ).first()


def open_session_for(
    session: Session, project_id: ProjectId, kind: str, ref: str
) -> AssistSessionModel | None:
    return session.scalars(
        select(AssistSessionModel)
        .where(
            AssistSessionModel.project_id == project_id,
            AssistSessionModel.target_kind == kind,
            AssistSessionModel.target_ref == ref,
            AssistSessionModel.status == AssistSessionStatus.OPEN.value,
        )
        .order_by(AssistSessionModel.row_id.desc())
    ).first()


def own_project_session(
    session: Session, project_id: ProjectId, author: str, now: datetime
) -> AssistSessionModel | None:
    return session.scalars(
        select(AssistSessionModel)
        .where(
            AssistSessionModel.project_id == project_id,
            AssistSessionModel.target_kind == _PROJECT_KIND,
            AssistSessionModel.author == author,
            AssistSessionModel.status == AssistSessionStatus.OPEN.value,
            AssistSessionModel.updated_at >= now - PROJECT_SESSION_REUSE,
        )
        .order_by(AssistSessionModel.row_id.desc())
    ).first()


def _next_session_id(session: Session, project_id: ProjectId) -> str:
    highest = 0
    for value in session.scalars(
        select(AssistSessionModel.session_id).where(AssistSessionModel.project_id == project_id)
    ):
        match = _ID_RE.match(value)
        if match is not None:
            highest = max(highest, int(match.group(1)))
    return f"AS-{highest + 1:0{_ID_WIDTH}d}"


def _insert[M: AssistSessionModel | AssistTurnModel](session: Session, model: M) -> M:
    """``add`` + ``flush`` в savepoint: нарушение уникальности откатывает только его."""
    ensure_outer_transaction(session)
    with session.begin_nested():
        session.add(model)
        session.flush()
    return model


def create_session(
    session: Session,
    project_id: ProjectId,
    *,
    kind: str,
    ref: str,
    uid: str | None,
    lens: str,
    author: str,
    title: str,
    context: list[ContextChip],
    now: datetime,
) -> AssistSessionModel:
    """Новая открытая сессия с ``AS-NNN``; ``IntegrityError`` по индексу предмета — наружу."""
    kind = AssistTargetKind(kind)
    for attempt in range(_ATTEMPTS):
        model = AssistSessionModel(
            project_id=project_id,
            session_id=_next_session_id(session, project_id),
            target_kind=kind,
            target_ref=ref,
            target_uid=uid,
            lens=lens,
            status=AssistSessionStatus.OPEN,
            author=author,
            title=title,
            context_json=context,
            created_at=now,
            updated_at=now,
        )
        try:
            return _insert(session, model)
        except IntegrityError as exc:
            lost_race = is_unique_violation(
                exc,
                constraint="uq_assist_session_id",
                table="assist_session",
                columns=("project_id", "session_id"),
            )
            if not lost_race or attempt == _ATTEMPTS - 1:
                raise
    raise AssertionError("unreachable")  # pragma: no cover


def get_or_create_open_session(
    session: Session,
    project_id: ProjectId,
    *,
    kind: str,
    ref: str,
    uid: str | None,
    lens: str,
    author: str,
    title: str,
    context: list[ContextChip],
    now: datetime,
) -> tuple[AssistSessionModel, bool]:
    """Открытая сессия предмета и признак «создана».

    У ``project`` уникального индекса нет: открытая сессия — своя у каждого автора, и
    переиспользуется, пока ею пользовались в последние сутки (ASI-076).
    """
    found = (
        own_project_session(session, project_id, author, now)
        if kind == _PROJECT_KIND
        else open_session_for(session, project_id, kind, ref)
    )
    if found is not None:
        return found, False
    try:
        created = create_session(
            session,
            project_id,
            kind=kind,
            ref=ref,
            uid=uid,
            lens=lens,
            author=author,
            title=title,
            context=context,
            now=now,
        )
    except IntegrityError as exc:
        won = is_unique_violation(
            exc,
            constraint="ux_assist_session_open_target",
            table="assist_session",
            columns=("project_id", "target_kind", "target_ref"),
        )
        found = open_session_for(session, project_id, kind, ref) if won else None
        if found is None:
            raise
        return found, False
    return created, True


def active_turn(session: Session, s: AssistSessionModel) -> AssistTurnModel | None:
    return session.scalars(
        select(AssistTurnModel).where(
            AssistTurnModel.session_id == s.row_id,
            AssistTurnModel.status.in_(
                [AssistTurnStatus.QUEUED.value, AssistTurnStatus.RUNNING.value]
            ),
        )
    ).first()


def create_turn(
    session: Session,
    s: AssistSessionModel,
    *,
    mode: str,
    requested_by: str,
    spend_actor: str,
    requester_role: AssistRequesterRole,
    protocol: str,
    model: str | None,
    lite_model: str | None,
    now: datetime,
) -> AssistTurnModel:
    """Новый ход в ``queued``; активный ход в сессии — ``AssistBusyError``."""
    mode = AssistMode(mode)
    for attempt in range(_ATTEMPTS):
        turn_no = (
            session.scalar(
                select(func.max(AssistTurnModel.turn_no)).where(
                    AssistTurnModel.session_id == s.row_id
                )
            )
            or 0
        ) + 1
        row = AssistTurnModel(
            session_id=s.row_id,
            turn_no=turn_no,
            mode=mode,
            status=AssistTurnStatus.QUEUED,
            requested_by=requested_by,
            spend_actor=spend_actor,
            requester_role=requester_role,
            protocol=protocol,
            model=model,
            lite_model=lite_model,
            created_at=now,
        )
        try:
            return _insert(session, row)
        except IntegrityError as exc:
            if is_unique_violation(
                exc,
                constraint="ux_assist_turn_active",
                table="assist_turn",
                columns=("session_id",),
            ):
                active = active_turn(session, s)
                if active is not None:
                    raise AssistBusyError(active.turn_no, active.requested_by) from exc
            elif not is_unique_violation(
                exc,
                constraint="uq_assist_turn_no",
                table="assist_turn",
                columns=("session_id", "turn_no"),
            ):
                raise
            if attempt == _ATTEMPTS - 1:
                raise
    raise AssertionError("unreachable")  # pragma: no cover


def append_message(
    session: Session,
    s: AssistSessionModel,
    *,
    turn: AssistTurnModel | None,
    role: str,
    kind: str,
    author: str,
    body: str,
    payload: AssistPayload | None = None,
    now: datetime,
) -> AssistMessageModel:
    """Реплика с ``seq = max + 1`` в сессии; ``role``/``kind`` вне перечисления — ``ValueError``."""
    role = AssistMessageRole(role)
    kind = AssistMessageKind(kind)
    seq = (
        session.scalar(
            select(func.max(AssistMessageModel.seq)).where(
                AssistMessageModel.session_id == s.row_id
            )
        )
        or 0
    ) + 1
    row = AssistMessageModel(
        session_id=s.row_id,
        turn_id=turn.row_id if turn is not None else None,
        seq=seq,
        role=role,
        kind=kind,
        author=author,
        body=body,
        payload_json=payload,
        created_at=now,
    )
    session.add(row)
    s.updated_at = now
    session.flush()
    return row


def messages(
    session: Session,
    s: AssistSessionModel,
    *,
    after_seq: int = 0,
    kinds: Collection[str] | None = None,
) -> list[AssistMessageModel]:
    stmt = select(AssistMessageModel).where(
        AssistMessageModel.session_id == s.row_id, AssistMessageModel.seq > after_seq
    )
    if kinds is not None:
        stmt = stmt.where(AssistMessageModel.kind.in_(list(kinds)))
    return list(session.scalars(stmt.order_by(AssistMessageModel.seq)))


def project_slug(session: Session, project_id: ProjectId) -> str:
    return session.scalars(select(ProjectModel.slug).where(ProjectModel.row_id == project_id)).one()


def delete_session(session: Session, row: AssistSessionModel) -> None:
    """Удалить сессию; ходы и реплики уходят каскадом БД."""
    session.delete(row)
    session.flush()
