"""ApprovalService — first-class decision gates (PCA-121, proposal 12).

Approvals pause tasks pending a human decision. On resolve the service
returns ``wake_hint`` — the linked task that was waiting for the decision, so
the agent working on it can continue.

Types: 'plan_review' | 'risky_action' | 'fm_escalation' | 'budget' | 'manual' | 'doc_patch'
Status: 'pending' | 'approved' | 'denied' | 'cancelled' | 'expired'

Invariant: at most one pending approval per task (enforced in ``request``).
A duplicate request auto-cancels the previous one with reason='superseded'.

Public API
----------
- ``request(session, project_id, …)`` → Approval
- ``get(session, project_id, approval_id)`` → Approval | None
- ``list_approvals(session, project_id, …)`` → paginated dict
- ``resolve(session, project_id, approval_id, decision, …)`` → Approval
- ``cancel(session, project_id, approval_id, reason)`` → Approval
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Final, TypedDict
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, JsonValue
from sqlalchemy import func, select

from cod_doc.domain.entities import ApprovalDecision, ApprovalStatus, ApprovalType
from cod_doc.infra.models import (
    ApprovalDocRevisionLinkModel,
    ApprovalModel,
    ApprovalTaskLinkModel,
)
from cod_doc.services import activity_service, request_identity
from cod_doc.services.run_id import get_current_run_id

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.curator_ops import CuratorOp

#: ACU-008 (RFC 28 §3.6): готовая правка документации от фонового куратора —
#: одна операция с diff, которую человек одобряет или отклоняет.
DOC_PATCH = ApprovalType.DOC_PATCH
VALID_TYPES = frozenset(t.value for t in ApprovalType)
VALID_STATUSES = frozenset(s.value for s in ApprovalStatus)
#: Статус одобрения, ждущего решения. Константа, а не литерал у вызывающих:
#: слово совпадает с легаси-алиасом статуса задачи, и страж
#: `test_task_status_write_canonicalisation` по литералу их не различит.
PENDING = ApprovalStatus.PENDING
# Default approval TTL per proposal 12 note (48 hours for single-user).
DEFAULT_TTL_HOURS = 48
#: ACU-008: сколько дней отказ человека подавляет то же предложение. Без
#: памяти куратор предлагал бы отклонённое каждую ночь; без срока — никогда
#: больше, даже когда документ вокруг уже изменился.
DENIAL_MEMORY_DAYS = 30
#: ASI-038 (RFC 37 §15.1): операции, решение по которым доступно ролям ниже
#: writer — те же две записи, что ``mcp.access_policy.QUESTION_ANSWER_TOOLS``
#: открывает напрямую. Право на конкретный вопрос решает объектная проверка.
_QUESTION_ANSWER_OPS: Final = frozenset({"question_answer", "question_option_add"})


class DocPatchPayload(BaseModel):
    """Ключи ``payload_json`` одобрения ``doc_patch``, по которым решение исполняется.

    Остальные (``diff``, ``rationale``, ``extra``…) проходят насквозь.
    """

    model_config = ConfigDict(extra="allow")

    op: str | None = ""
    args: dict[str, JsonValue] | None = None
    base_revision_id: str | None = None


class ApprovalPayload(TypedDict):
    """Одобрение в JSON: ``approval_list`` / ``approval_get``, CLI ``--json``, веб."""

    approval_id: str
    approval_type: ApprovalType | str
    status: ApprovalStatus | str
    requested_by: str
    requested_at: str | None
    resolved_by: str | None
    resolved_at: str | None
    payload: dict[str, object]
    expires_at: str | None
    decision_comment: str | None
    run_id: str | None
    linked_task_refs: list[str]
    linked_doc_revision_ids: list[str]


class ApprovalListPayload(TypedDict):
    items: list[ApprovalPayload]
    total: int
    limit: int
    offset: int


class WakeHintPayload(TypedDict):
    reason: str
    task_id: str
    approval_id: str
    decision: ApprovalDecision
    comment: str | None


class ApprovalResolutionPayload(TypedDict):
    """Итог ``resolve``; ``applied`` — ответ операции, у каждой свой."""

    approval: ApprovalPayload
    wake_hint: WakeHintPayload | None
    applied: Mapping[str, object] | None
    revision_id: str | None


@dataclass
class Approval:
    row_id: int
    approval_id: str
    project_id: ProjectId
    approval_type: ApprovalType
    status: ApprovalStatus
    requested_by: str
    requested_at: datetime
    resolved_by: str | None
    resolved_at: datetime | None
    payload: dict[str, object]
    expires_at: datetime | None
    decision_comment: str | None
    run_id: str | None
    linked_task_refs: list[str]
    linked_doc_revision_ids: list[str]


def _to_domain(m: ApprovalModel, session: Session) -> Approval:
    task_refs = list(
        session.execute(
            select(ApprovalTaskLinkModel.task_ref)
            .where(ApprovalTaskLinkModel.approval_id == m.row_id)
            .order_by(ApprovalTaskLinkModel.row_id)
        ).scalars()
    )
    doc_revs = list(
        session.execute(
            select(ApprovalDocRevisionLinkModel.revision_id)
            .where(ApprovalDocRevisionLinkModel.approval_id == m.row_id)
            .order_by(ApprovalDocRevisionLinkModel.row_id)
        ).scalars()
    )
    return Approval(
        row_id=m.row_id,
        approval_id=m.approval_id,
        project_id=m.project_id,
        approval_type=m.approval_type,
        status=m.status,
        requested_by=m.requested_by,
        requested_at=m.requested_at,
        resolved_by=m.resolved_by,
        resolved_at=m.resolved_at,
        payload=m.payload_json or {},
        expires_at=m.expires_at,
        decision_comment=m.decision_comment,
        run_id=m.run_id,
        linked_task_refs=task_refs,
        linked_doc_revision_ids=doc_revs,
    )


def _approval_to_dict(a: Approval) -> ApprovalPayload:
    return {
        "approval_id": a.approval_id,
        "approval_type": a.approval_type,
        "status": a.status,
        "requested_by": a.requested_by,
        "requested_at": a.requested_at.isoformat(),
        "resolved_by": a.resolved_by,
        "resolved_at": a.resolved_at.isoformat() if a.resolved_at else None,
        "payload": a.payload,
        "expires_at": a.expires_at.isoformat() if a.expires_at else None,
        "decision_comment": a.decision_comment,
        "run_id": a.run_id,
        "linked_task_refs": a.linked_task_refs,
        "linked_doc_revision_ids": a.linked_doc_revision_ids,
    }


def to_dict(approval: Approval) -> ApprovalPayload:
    """JSON-safe форма одобрения — та же, что отдают ``list_approvals`` и ``resolve``."""
    return _approval_to_dict(approval)


def _cancel_existing_pending(
    session: Session,
    project_id: ProjectId,
    task_refs: list[str],
    reason: str = "superseded",
) -> None:
    """Cancel any pending approvals already linked to the same tasks."""
    if not task_refs:
        return
    # Find pending approval rows that have at least one link to these tasks.
    existing_links = session.execute(
        select(ApprovalTaskLinkModel.approval_id).where(
            ApprovalTaskLinkModel.task_ref.in_(task_refs)
        )
    ).scalars()
    pending_ids = set(existing_links)
    if not pending_ids:
        return
    pending = list(
        session.execute(
            select(ApprovalModel).where(
                ApprovalModel.row_id.in_(pending_ids),
                ApprovalModel.project_id == project_id,
                ApprovalModel.status == PENDING,
            )
        ).scalars()
    )
    now = datetime.now(UTC)
    for a in pending:
        a.status = ApprovalStatus.CANCELLED
        a.resolved_at = now
        a.decision_comment = reason
    session.flush()


def request(
    session: Session,
    project_id: ProjectId,
    *,
    approval_type: str,
    requested_by: str,
    payload: Mapping[str, object] | None = None,
    linked_task_refs: list[str] | None = None,
    linked_doc_revision_ids: list[str] | None = None,
    expires_in_hours: int | None = DEFAULT_TTL_HOURS,
) -> Approval:
    """Create a new approval request.

    If any of the linked tasks already have a pending approval, that approval
    is auto-cancelled with reason='superseded' before creating the new one.
    """
    if approval_type not in VALID_TYPES:
        raise ValueError(f"Invalid approval_type {approval_type!r}. Valid: {sorted(VALID_TYPES)}")

    task_refs = linked_task_refs or []
    doc_revs = linked_doc_revision_ids or []

    # Enforce single-pending-per-task invariant.
    _cancel_existing_pending(session, project_id, task_refs)

    expires_at = (
        datetime.now(UTC) + timedelta(hours=expires_in_hours)
        if expires_in_hours is not None
        else None
    )

    m = ApprovalModel(
        approval_id=str(uuid4()),
        project_id=project_id,
        approval_type=ApprovalType(approval_type),
        status=PENDING,
        requested_by=requested_by,
        payload_json=dict(payload or {}),
        expires_at=expires_at,
        run_id=get_current_run_id(),
    )
    session.add(m)
    session.flush()

    for ref in task_refs:
        session.add(ApprovalTaskLinkModel(approval_id=m.row_id, task_ref=ref))
    for rev_id in doc_revs:
        session.add(ApprovalDocRevisionLinkModel(approval_id=m.row_id, revision_id=rev_id))
    session.flush()

    activity_service.emit_for_write(
        session,
        project_id,
        "approval.requested",
        requested_by,
        scope_kind="approval",
        scope_id=m.approval_id,
        payload={
            "approval_type": approval_type,
            "linked_task_refs": task_refs,
            "linked_doc_revision_ids": doc_revs,
            **({"session_id": sid} if (sid := _session_id(payload or {})) else {}),
        },
        summary=f"Approval {m.approval_id} requested ({approval_type})",
    )

    # PCA-913: auto-transition linked in_progress tasks → in_review so the
    # agent knows the task is paused pending human decision.
    from cod_doc.domain.entities import TaskStatus
    from cod_doc.services import task_service as _task_svc

    _IN_PROGRESS_STATUSES = {"in_progress", "in-progress"}
    for ref in task_refs:
        try:
            task = _task_svc.get(session, ref, project_id=project_id)
            if task is not None and task.status.value in _IN_PROGRESS_STATUSES:
                _task_svc.update_status(
                    session,
                    project_id=project_id,
                    task_id=ref,
                    new_status=TaskStatus.IN_REVIEW,
                    author=f"approval:{m.approval_id}",
                    reason="approval_requested",
                    strict=False,
                )
        except Exception:
            pass  # best-effort; approval creation must not fail due to this

    return _to_domain(m, session)


@dataclass(slots=True, frozen=True)
class DocPatchRequest:
    """Итог :func:`request_doc_patch`.

    ``outcome``: ``created`` — новый approval; ``duplicate`` — такой же уже
    ждёт решения, возвращён он; ``suppressed`` — такой же отклонён меньше
    :data:`DENIAL_MEMORY_DAYS` назад, approval нет.
    """

    outcome: str
    fingerprint: str
    approval: Approval | None


def doc_patch_fingerprint(op: str, args: Mapping[str, object]) -> str:
    """Отпечаток предложения: операция и её аргументы, без diff и обоснования.

    Diff и текст обоснования модель формулирует каждый раз по-разному; сама
    правка — нет. Ключи сортируются, чтобы порядок в словаре не делал из
    одного предложения два. ``comment_ids`` (ASI-063) — не правка, а список
    учтённых ею комментариев: то же тело с другим набором — то же предложение.
    """
    canonical = json.dumps(
        {"op": op, "args": {k: v for k, v in args.items() if k != "comment_ids"}},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def request_doc_patch(
    session: Session,
    project_id: ProjectId,
    *,
    op: str,
    args: Mapping[str, object],
    diff: str,
    rationale: str,
    base_revision_id: str | None = None,
    requested_by: str = "agent:curator",
    extra: Mapping[str, object] | None = None,
    expires_in_hours: int | None = DEFAULT_TTL_HOURS,
    now: datetime | None = None,
) -> DocPatchRequest:
    """ACU-008 (RFC 28 §3.3 п.4–5, §3.6): предложить правку документации.

    Payload: ``{op, args, base_revision_id, fingerprint, diff, rationale,
    run_id}``. ``base_revision_id`` — голова, на которую рассчитана правка:
    разойдётся к моменту одобрения — исполнитель (ACU-009) правку не
    применит. Повтор того же предложения не плодит approval: ждущий — тот
    же, недавно отклонённый — молчит. ``now`` — для тестов памяти отказа.

    ``extra`` (ASI-038) — данные предлагавшего (``session_id``, ``turn_no``,
    ``basis``…): лежат в ``payload["extra"]``, в отпечаток не входят, при
    ``duplicate`` у существующего approval не перезаписываются.
    """
    if not op.strip():
        raise ValueError("doc_patch: op обязателен")
    if not diff.strip():
        raise ValueError("doc_patch: пустой diff — предлагать нечего")
    fingerprint = doc_patch_fingerprint(op, args)
    moment = now or datetime.now(UTC)
    remembered_since = moment - timedelta(days=DENIAL_MEMORY_DAYS)

    same = session.execute(
        select(ApprovalModel).where(
            ApprovalModel.project_id == project_id,
            ApprovalModel.approval_type == DOC_PATCH,
            ApprovalModel.status.in_((PENDING, ApprovalStatus.DENIED)),
        )
    ).scalars()
    for model in same:
        if (model.payload_json or {}).get("fingerprint") != fingerprint:
            continue
        if model.status == PENDING:
            return DocPatchRequest("duplicate", fingerprint, _to_domain(model, session))
        if model.resolved_at is not None and _as_utc(model.resolved_at) > remembered_since:
            return DocPatchRequest("suppressed", fingerprint, None)

    approval = request(
        session,
        project_id,
        approval_type=DOC_PATCH,
        requested_by=requested_by,
        payload={
            "op": op,
            "args": args,
            "base_revision_id": base_revision_id,
            "fingerprint": fingerprint,
            "diff": diff,
            "rationale": rationale,
            "run_id": get_current_run_id(),
            **({"extra": dict(extra)} if extra is not None else {}),
        },
        expires_in_hours=expires_in_hours,
    )
    return DocPatchRequest("created", fingerprint, approval)


def count_pending(session: Session, project_id: ProjectId, approval_ids: Sequence[str]) -> int:
    """Сколько из ``approval_ids`` ещё ждут решения."""
    if not approval_ids:
        return 0
    return int(
        session.execute(
            select(func.count())
            .select_from(ApprovalModel)
            .where(
                ApprovalModel.project_id == project_id,
                ApprovalModel.approval_id.in_(approval_ids),
                ApprovalModel.status == PENDING,
            )
        ).scalar_one()
    )


def _session_id(payload: Mapping[str, object]) -> str | None:
    """Сессия ассистента из ``extra`` — единственный его ключ, который читает сервис."""
    extra = payload.get("extra")
    session_id = extra.get("session_id") if isinstance(extra, Mapping) else None
    return session_id if isinstance(session_id, str) else None


def _provenance(m: ApprovalModel) -> dict[str, object]:
    """Происхождение решения для payload события: что, кем и в какой сессии предложено."""
    payload = m.payload_json or {}
    return {
        "op": payload.get("op"),
        "proposed_by": m.requested_by,
        "session_id": _session_id(payload),
    }


def _object_preauthorized(
    session: Session, project_id: ProjectId, m: ApprovalModel, author: str
) -> bool:
    """Право решить approval; значение — ``preauthorized`` для событий решения.

    Роли ниже writer решают только ``doc_patch`` с операцией из
    :data:`_QUESTION_ANSWER_OPS` — и только по вопросу, на который вправе
    ответить сами (``check_question_answer``). Всё остальное — обычный
    ``check_write``, но здесь, до изменения статуса: отказ оставляет approval
    ``pending``, а не полагается на откат транзакции вызывающим.
    """
    # Не ``DocPatchPayload``: предложение неверной формы нельзя исполнить, но отклонить можно.
    payload = m.payload_json or {}
    if m.approval_type != DOC_PATCH or payload.get("op") not in _QUESTION_ANSWER_OPS:
        request_identity.check_write(author)
        return False
    from cod_doc.services import question_service

    args = payload.get("args")
    question_id = str(args.get("question_id", "")) if isinstance(args, Mapping) else ""
    question = question_service.get(session, project_id, question_id)
    # Вопроса уже нет — owner неизвестен: reader получит отказ, остальным остаётся deny.
    owner = question.owner if question is not None else None
    return request_identity.check_question_answer(author, owner, question_id)


def _as_utc(moment: datetime) -> datetime:
    """SQLite отдаёт время без зоны, хоть колонка и timezone=True."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def get(session: Session, project_id: ProjectId, approval_id: str) -> Approval | None:
    m = session.execute(
        select(ApprovalModel).where(
            ApprovalModel.approval_id == approval_id,
            ApprovalModel.project_id == project_id,
        )
    ).scalar_one_or_none()
    return _to_domain(m, session) if m is not None else None


def list_approvals(
    session: Session,
    project_id: ProjectId,
    *,
    status: str | None = None,
    approval_type: str | None = None,
    since: datetime | None = None,
    requested_by: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> ApprovalListPayload:
    base = select(ApprovalModel).where(ApprovalModel.project_id == project_id)
    count_q = (
        select(func.count())
        .select_from(ApprovalModel)
        .where(ApprovalModel.project_id == project_id)
    )
    if status is not None:
        base = base.where(ApprovalModel.status == status)
        count_q = count_q.where(ApprovalModel.status == status)
    if approval_type is not None:
        base = base.where(ApprovalModel.approval_type == approval_type)
        count_q = count_q.where(ApprovalModel.approval_type == approval_type)
    if since is not None:
        base = base.where(ApprovalModel.requested_at >= since)
        count_q = count_q.where(ApprovalModel.requested_at >= since)
    if requested_by is not None:
        base = base.where(ApprovalModel.requested_by == requested_by)
        count_q = count_q.where(ApprovalModel.requested_by == requested_by)

    total = int(session.execute(count_q).scalar_one() or 0)
    rows = list(
        session.execute(
            base.order_by(ApprovalModel.requested_at.desc(), ApprovalModel.row_id.desc())
            .limit(limit)
            .offset(offset)
        ).scalars()
    )

    return {
        "items": [_approval_to_dict(_to_domain(m, session)) for m in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def resolve(
    session: Session,
    project_id: ProjectId,
    approval_id: str,
    *,
    decision: str,
    resolved_by: str,
    comment: str | None = None,
    edited_args: Mapping[str, object] | None = None,
) -> ApprovalResolutionPayload:
    """Approve or deny. Returns the updated approval dict + wake_hint for callers.

    ``wake_hint`` names the first linked task, the decision and its comment —
    what the agent working on that task needs to continue. It is None if no
    tasks were linked. The built-in orchestrator cannot take it: it runs only
    YAML tasks (DEBT-036).

    ``edited_args`` (ASI-038) — одобрить ``doc_patch`` с правлеными аргументами:
    применяются они, исходные остаются в ``payload["args"]``, применённые — в
    ``payload["applied_args"]`` / ``["applied_diff"]``. Предмет правки
    (``CuratorOp.subject_keys``) менять нельзя; аргументы проходят ``preview``
    операции. ``revision_id`` в результате — голова предмета после применения
    (операции с ``head_kind == "revision"``), иначе ``None``.
    """
    from cod_doc.services import curator_ops

    if decision not in ("approve", "deny"):
        raise ValueError("decision must be 'approve' or 'deny'")

    m = session.execute(
        select(ApprovalModel).where(
            ApprovalModel.approval_id == approval_id,
            ApprovalModel.project_id == project_id,
        )
    ).scalar_one_or_none()
    if m is None:
        raise LookupError(f"Approval '{approval_id}' not found.")
    if m.status != PENDING:
        raise ValueError(f"Approval is already {str(m.status)!r}, cannot resolve.")

    payload = m.payload_json or {}
    applies = m.approval_type == DOC_PATCH and decision == "approve"
    if edited_args is not None and not applies:
        raise ValueError("edited_args допустимы только при approve предложения doc_patch")
    # До любой записи: отказ в доступе и негодные edited_args оставляют approval pending.
    preauthorized = _object_preauthorized(session, project_id, m, resolved_by)
    patch = DocPatchPayload.model_validate(payload) if applies else None
    args: Mapping[str, object] = dict((patch.args if patch else None) or {})
    op: CuratorOp | None = None
    applied_diff: str | None = None
    if patch is not None:
        op = curator_ops.require(str(patch.op))
        if edited_args is not None:
            if any(edited_args.get(k) != args.get(k) for k in op.subject_keys):
                raise ValueError(
                    f"edited_args меняют предмет правки: {list(op.subject_keys)} править нельзя"
                )
            applied_diff = op.preview(session, project_id, edited_args)
        stale = _doc_patch_stale_reason(session, project_id, patch)
        if stale is not None:
            return _expire_stale(
                session,
                project_id,
                m,
                resolved_by=resolved_by,
                reason=stale,
                preauthorized=preauthorized,
            )

    verdict = ApprovalDecision(decision)
    m.status = (
        ApprovalStatus.APPROVED if verdict is ApprovalDecision.APPROVE else ApprovalStatus.DENIED
    )
    m.resolved_by = resolved_by
    m.resolved_at = datetime.now(UTC)
    m.decision_comment = comment
    if edited_args is not None:
        m.decision_comment = comment or "edited"
        # Новый словарь: JSON-колонка без MutableDict мутацию на месте не видит.
        m.payload_json = {
            **payload,
            "applied_args": dict(edited_args),
            "applied_diff": applied_diff,
        }
        args = dict(edited_args)
    session.flush()

    activity_service.emit_for_write(
        session,
        project_id,
        "approval.resolved",
        resolved_by,
        scope_kind="approval",
        scope_id=approval_id,
        payload={
            "decision": decision,
            "comment": comment,
            **_provenance(m),
            "edited": edited_args is not None,
        },
        summary=f"Approval {approval_id} {decision}d",
        preauthorized=preauthorized,
    )

    # ACU-009: одобренный doc_patch исполняется здесь же, в транзакции
    # решения. Исключение в операции откатывает и само одобрение — approval
    # не может остаться `approved` с неприменённой правкой.
    applied: Mapping[str, object] | None = None
    revision_id: str | None = None
    if op is not None:
        applied = op.apply(
            session,
            project_id,
            args,
            resolved_by,
            curator_ops.ApplyContext(approval_id=m.approval_id, proposed_by=m.requested_by),
        )
        if op.head_kind == "revision":
            revision_id = op.head(session, project_id, args)

    domain = _to_domain(m, session)

    # Build wake hint — the first linked task gets the wake.
    wake_hint: WakeHintPayload | None = None
    if domain.linked_task_refs:
        first_task = domain.linked_task_refs[0]
        wake_hint = {
            "reason": "approval_resolved",
            "task_id": first_task,
            "approval_id": approval_id,
            "decision": verdict,
            "comment": comment,
        }

    return {
        "approval": _approval_to_dict(domain),
        "wake_hint": wake_hint,
        "applied": applied,
        "revision_id": revision_id,
    }


def _doc_patch_stale_reason(
    session: Session, project_id: ProjectId, patch: DocPatchPayload
) -> str | None:
    """Почему doc_patch устарел, или None. Незнакомая операция — ошибка сразу.

    Сверяется голова ревизий предмета правки с той, на которую правка
    рассчитана. ``base_revision_id`` пуст — предлагавший сверку не просил.
    """
    from cod_doc.services import curator_ops

    op = curator_ops.require(str(patch.op))
    base = patch.base_revision_id
    if base is None:
        return None
    head = op.head(session, project_id, dict(patch.args or {}))
    if head != base:
        return f"stale_base: правка рассчитана на {base}, голова сейчас {head}"
    return None


def _expire_stale(
    session: Session,
    project_id: ProjectId,
    m: ApprovalModel,
    *,
    resolved_by: str,
    reason: str,
    preauthorized: bool,
) -> ApprovalResolutionPayload:
    """Одобрение пришло к устаревшей правке: approval истекает, ничего не пишется."""
    m.status = ApprovalStatus.EXPIRED
    m.resolved_by = resolved_by
    m.resolved_at = datetime.now(UTC)
    m.decision_comment = reason
    session.flush()
    activity_service.emit_for_write(
        session,
        project_id,
        "approval.expired",
        resolved_by,
        scope_kind="approval",
        scope_id=m.approval_id,
        payload={"reason": reason, **_provenance(m)},
        summary=f"Approval {m.approval_id} expired: {reason}",
        preauthorized=preauthorized,
    )
    return {
        "approval": _approval_to_dict(_to_domain(m, session)),
        "wake_hint": None,
        "applied": None,
        "revision_id": None,
    }


def cancel(
    session: Session,
    project_id: ProjectId,
    approval_id: str,
    *,
    reason: str,
    cancelled_by: str = "mcp",
) -> Approval:
    m = session.execute(
        select(ApprovalModel).where(
            ApprovalModel.approval_id == approval_id,
            ApprovalModel.project_id == project_id,
        )
    ).scalar_one_or_none()
    if m is None:
        raise LookupError(f"Approval '{approval_id}' not found.")
    if m.status != PENDING:
        raise ValueError(
            f"Only pending approvals can be cancelled; current status={str(m.status)!r}."
        )

    m.status = ApprovalStatus.CANCELLED
    m.resolved_by = cancelled_by
    m.resolved_at = datetime.now(UTC)
    m.decision_comment = reason
    session.flush()

    activity_service.emit_for_write(
        session,
        project_id,
        "approval.cancelled",
        cancelled_by,
        scope_kind="approval",
        scope_id=approval_id,
        payload={"reason": reason},
        summary=f"Approval {approval_id} cancelled",
    )

    return _to_domain(m, session)
