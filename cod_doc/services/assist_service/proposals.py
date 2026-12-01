"""Действие ``propose`` → ждущие решения approval ``doc_patch`` (RFC 37 §10, §13.4, §14.3, §22).

Модуль ничего не меняет в предметах: проверяет операцию по набору хода, строит diff через
``CuratorOp.preview``, фиксирует голову предмета и пишет approval и реплику. Правку вносит
человек одобрением (``approval_service.resolve``). ``op.apply`` здесь не вызывается.
Транзакций модуль не открывает: все approval одного действия и их реплики — в транзакции шага.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Final, Literal

from cod_doc.domain.entities import ASSIST_AUTHOR, AssistMessageKind
from cod_doc.services import approval_service, curator_ops

from . import audit, citations, store

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.config import AssistSettings
    from cod_doc.infra.models import AssistSessionModel, AssistTurnModel

    from .citations import Block
    from .lenses import TargetInfo

__all__ = ["ProposalDraft", "ProposalOutcome", "op_line", "pending_ids", "propose"]

Outcome = Literal["created", "duplicate", "suppressed", "rejected", "max_pending"]


@dataclass(frozen=True, slots=True)
class ProposalDraft:
    """Одно предложение из действия модели; ``basis`` уже проверен ``citations``."""

    op: str
    args: dict[str, Any]
    rationale: str
    basis: tuple[str, ...]
    body_blocks: Mapping[str, Sequence[Block]] | None = None


@dataclass(frozen=True, slots=True)
class ProposalOutcome:
    op: str
    outcome: Outcome
    approval_id: str | None
    detail: str  # причина отказа — текст для починки моделью и для человека; иначе пусто
    dropped_blocks: tuple[str, ...] = ()


def _ref(arg: str) -> Callable[[TargetInfo], dict[str, Any]]:
    return lambda t: {arg: t.ref}


#: Операция → (вид предмета сессии или None — любой, аргументы по умолчанию из предмета).
#: Операция сессию не читает: всё нужное лежит в ``args``, от них считается отпечаток.
_SUBJECT: Final[Mapping[str, tuple[str | None, Callable[[TargetInfo], dict[str, Any]]]]] = {
    "question_create": (None, lambda t: {"about": [t.graph_ref]} if t.graph_ref else {}),
    "adr_create": ("question", lambda t: {"resolves": [t.graph_ref]}),
    "section_patch": (
        "section",
        lambda t: dict(zip(("doc_key", "anchor"), t.ref.split("#", 1), strict=False)),
    ),
    "question_update": ("question", _ref("question_id")),
    "question_option_add": ("question", _ref("question_id")),
    "question_option_update": ("question", _ref("question_id")),
    "question_answer": ("question", _ref("question_id")),
    "task_create": ("plan", _ref("plan_scope")),
    "task_update": ("task", _ref("task_id")),
    "task_add_dependency": ("task", _ref("task_id")),
    "adr_update": ("adr", _ref("adr_id")),
    "story_add_criterion": ("story", _ref("story_id")),
    "finding_dismiss": ("finding", _ref("finding_uid")),
    # диапазон a..b: пояснение относится к его концу
    "revision_annotate": ("revision", lambda t: {"revision_id": t.ref.rpartition("..")[2]}),
}
#: Аргумент, который обязан совпасть с предметом сессии: модель не поясняет чужую ревизию.
_PINNED: Final[Mapping[str, str]] = {"revision_annotate": "revision_id"}
#: Та же операция при другом виде предмета: задача по истории (ASI-069).
_SUBJECT_ALT: Final[Mapping[tuple[str, str], Callable[[TargetInfo], dict[str, Any]]]] = {
    ("task_create", "story"): _ref("story_id"),
}


def _with_subject(op: str, args: Mapping[str, Any], target: TargetInfo) -> dict[str, Any]:
    """Дописать предмет сессии; заданное моделью не перезаписывается (линза вопроса правит ADR)."""
    if (alt := _SUBJECT_ALT.get((op, target.kind))) is not None:
        return {**alt(target), **args}
    entry = _SUBJECT.get(op)
    if entry is None or entry[0] not in (None, target.kind):
        return dict(args)
    return {**entry[1](target), **args}


def op_line(op: str) -> str:
    """Строка операции для промпта: ``op(a, b, [c]) — a: …; c: …``; поля тела — отдельно."""
    params = curator_ops.require(op).params
    spec = citations.STRICT_CITE_OPS.get(op)
    blocks = spec.fields if spec else ()
    about = {n: d for n, d in {**params.required, **params.optional}.items() if n not in blocks}
    names = [n if n in params.required else f"[{n}]" for n in about]
    line = f"- {op}({', '.join(names)}) — " + "; ".join(f"{n}: {d}" for n, d in about.items())
    return line + (f"; только в body_blocks: {', '.join(blocks)}" if blocks else "")


def pending_ids(session: Session, row: AssistSessionModel) -> list[str]:
    """``approval_id`` из реплик ``proposal`` сессии (в любом статусе решения), без повторов."""
    cards = store.messages(session, row, kinds=[AssistMessageKind.PROPOSAL.value])
    payloads = (m.payload_json for m in cards)
    return list(dict.fromkeys(str(p["approval_id"]) for p in payloads if isinstance(p, dict)))


def _one(
    session: Session,
    project_id: int,
    draft: ProposalDraft,
    *,
    row: AssistSessionModel,
    turn: AssistTurnModel,
    target: TargetInfo,
    allowed_ops: Collection[str],
    known: Sequence[str],
    cfg: AssistSettings,
    now: datetime,
) -> tuple[ProposalOutcome, dict[str, Any]]:
    def refuse(
        outcome: Outcome, detail: str, dropped: tuple[str, ...] = ()
    ) -> tuple[ProposalOutcome, dict[str, Any]]:
        return ProposalOutcome(draft.op, outcome, None, detail, dropped), {}

    if approval_service.count_pending(session, project_id, known) >= cfg.max_pending:
        return refuse(
            "max_pending", f"в сессии уже {cfg.max_pending} ждущих предложений: разберите их"
        )
    if draft.op not in allowed_ops:
        allowed = ", ".join(sorted(allowed_ops)) or "нет"
        return refuse("rejected", f"операция {draft.op!r} недоступна; допустимы: {allowed}")
    pin = _PINNED.get(draft.op)
    if (
        pin
        and target.kind == _SUBJECT[draft.op][0]
        and draft.args.get(pin, target.ref) != target.ref
    ):
        return refuse("rejected", f"{pin} — только предмет сессии: {target.ref}")
    try:
        strict = citations.assemble_strict(
            draft.op, _with_subject(draft.op, draft.args, target), draft.body_blocks
        )
    except citations.StrictCiteError as exc:
        return refuse("rejected", str(exc), exc.dropped)
    args, dropped = strict.args, strict.dropped
    try:
        op = curator_ops.require(draft.op)
        diff = op.preview(session, project_id, args)
        base = op.head(session, project_id, args)
    except curator_ops.CuratorOpError as exc:
        # Отказ операции мог вызвать сам фильтр (пустой resolution, «нет изменений»).
        lost = f"; блоки без цитаты отброшены: {' | '.join(dropped)}" if dropped else ""
        return refuse("rejected", f"{exc}{lost}", dropped)
    extra = {
        "session_id": row.session_id,
        "turn_no": turn.turn_no,
        "basis": list(dict.fromkeys((*draft.basis, *strict.cites))),
        "dropped_blocks": list(dropped),
        "proposed_by": turn.requested_by,  # чей ход; автор предложения — agent:assist
    }
    with audit.as_assistant():
        result = approval_service.request_doc_patch(
            session,
            project_id,
            op=draft.op,
            args=args,
            diff=diff,
            rationale=draft.rationale,
            base_revision_id=base,
            requested_by=ASSIST_AUTHOR,
            extra=extra,
            expires_in_hours=cfg.proposal_ttl_hours,
            now=now,
        )
    if result.approval is None:
        days = approval_service.DENIAL_MEMORY_DAYS
        return refuse("suppressed", f"такое же предложение отклонено меньше {days} дней назад")
    outcome: Outcome = "created" if result.outcome == "created" else "duplicate"
    return ProposalOutcome(draft.op, outcome, result.approval.approval_id, "", dropped), extra


def propose(
    session: Session,
    project_id: int,
    *,
    row: AssistSessionModel,
    turn: AssistTurnModel,
    target: TargetInfo,
    allowed_ops: Collection[str],
    drafts: Sequence[ProposalDraft],
    cfg: AssistSettings,
    now: datetime | None = None,
    sources: Sequence[str] | None = None,
) -> list[ProposalOutcome]:
    """Исходы в порядке предложений; на каждое — реплика ``proposal`` либо ``error``.

    ``allowed_ops`` — ``Lens.ops[mode]``, пересечённый с правами вызывающего
    (``policy.allowed_ops``). Потолок ``assist.max_pending`` считает ждущие предложения сессии.
    ``sources`` — что видела модель хода; без них обоснование в запрос модели не повторяется.
    """
    known = pending_ids(session, row)
    now = now or datetime.now(UTC)
    outcomes = []
    for draft in drafts:
        out, extra = _one(
            session, project_id, draft, row=row, turn=turn, target=target,
            allowed_ops=allowed_ops, known=known, cfg=cfg, now=now,
        )  # fmt: skip
        outcomes.append(out)
        if out.approval_id is None:
            kind, body = AssistMessageKind.ERROR, f"Предложение {out.op} не создано: {out.detail}."
            payload: dict[str, Any] = {"code": out.outcome, "op": out.op, "retryable": False}
            if out.dropped_blocks:
                payload["dropped_blocks"] = list(out.dropped_blocks)
        else:
            known.append(out.approval_id)
            kind, body = AssistMessageKind.PROPOSAL, draft.rationale
            payload = {
                "approval_id": out.approval_id,
                "op": out.op,
                "basis": extra["basis"],
                "dropped_blocks": extra["dropped_blocks"],
                "outcome": out.outcome,
            }
            if sources is not None:
                payload["sources"] = list(sources)
        store.append_message(
            session, row, turn=turn, role="agent", kind=kind.value, author=ASSIST_AUTHOR,
            body=body, payload=payload, now=now,
        )  # fmt: skip
    return outcomes
