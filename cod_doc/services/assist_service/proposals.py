"""Действие ``propose`` → ждущие решения approval ``doc_patch`` (RFC 37 §10, §13.4, §14.3, §22).

Модуль ничего не меняет в предметах: проверяет операцию по набору хода, строит diff через
``CuratorOp.preview``, фиксирует голову предмета и пишет approval и реплику. Правку вносит
человек одобрением (``approval_service.resolve``). ``op.apply`` здесь не вызывается.
Транзакций модуль не открывает: все approval одного действия и их реплики — в транзакции шага.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Literal

from cod_doc.domain.entities import ASSIST_AUTHOR, AssistMessageKind
from cod_doc.services import approval_service, curator_ops

from . import audit, citations, lens_context, store
from .errors import AssistError
from .lenses import TargetRef, resolve_target

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.config import AssistSettings
    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonMapping, JsonObject
    from cod_doc.infra.models import AssistSessionModel, AssistTurnModel
    from cod_doc.services.llm_privacy import PrivacyPolicy

    from .citations import Block
    from .lenses import TargetInfo

__all__ = ["ProposalDraft", "ProposalOutcome", "op_line", "pending_ids", "propose"]

Outcome = Literal["created", "duplicate", "suppressed", "rejected", "max_pending"]


@dataclass(frozen=True, slots=True)
class ProposalDraft:
    """Одно предложение из действия модели; ``basis`` уже проверен ``citations``."""

    op: str
    args: JsonObject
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


def _ref(arg: str) -> Callable[[TargetInfo], JsonObject]:
    return lambda t: {arg: t.ref}


#: Операция → (вид предмета сессии или None — любой, аргументы по умолчанию из предмета).
#: Операция сессию не читает: всё нужное лежит в ``args``, от них считается отпечаток.
_SUBJECT: Final[Mapping[str, tuple[str | None, Callable[[TargetInfo], JsonObject]]]] = {
    "question_create": (None, lambda t: {"about": [t.graph_ref]} if t.graph_ref else {}),
    "adr_create": ("question", lambda t: {"resolves": [t.graph_ref]}),
    "section_patch": (
        "section",
        lambda t: {k: v for k, v in zip(("doc_key", "anchor"), t.ref.split("#", 1), strict=False)},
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
_SUBJECT_ALT: Final[Mapping[tuple[str, str], Callable[[TargetInfo], JsonObject]]] = {
    ("task_create", "story"): _ref("story_id"),
}


#: Аргумент операции → вид объекта, который он называет (ASI-089).
_ARG_KINDS: Final[Mapping[str, str]] = {
    "question_id": "question", "adr_id": "adr", "by_adr": "adr", "task_id": "task",
    "blocker_task_id": "task", "blocked_by": "task", "story_id": "story", "plan_scope": "plan",
    "finding_uid": "finding", "revision_id": "revision",
}  # fmt: skip
#: Аргументы со ссылками ``kind:key`` (одной или списком).
_REF_ARGS: Final = ("about", "resolves", "from_ref", "to_ref")
_ANCHOR_ARGS: Final = ("anchor", "section_anchor", "after_anchor")


def _named_refs(args: JsonMapping) -> list[str]:
    """Объекты, которые называют аргументы операции, в грамматике RFC 39."""

    def many(v: object) -> list[str]:
        return [str(x) for x in v] if isinstance(v, list) else [str(v)] if v else []

    out = [f"{kind}:{x}" for arg, kind in _ARG_KINDS.items() for x in many(args.get(arg))]
    out += [r for arg in _REF_ARGS for r in many(args.get(arg))]
    out += [f"code:{p}" for p in many(args.get("affects_files"))]
    if doc := args.get("doc_key"):
        out.append(f"document:{doc}")
        out += [f"section:{doc}#{a}" for arg in _ANCHOR_ARGS for a in many(args.get(arg))]
    if (kind := args.get("to_kind")) and args.get("question_id"):
        out += [f"{kind}:{x}" for x in (*many(args.get("old")), *many(args.get("new")))]
    return out


def _closed_arg(
    session: Session, project_id: ProjectId, args: JsonMapping, policy: PrivacyPolicy
) -> str | None:
    """Первый объект аргументов, закрытый от LLM тем же гейтом, что предмет хода."""
    for ref in _named_refs(args):
        if lens_context.source_closed(session, project_id, ref, policy) is not None:
            return ref
        try:
            _, info = resolve_target(session, project_id, TargetRef.parse(ref))
        except AssistError, ValueError:
            continue  # объекта нет (или вида нет у линз): операция сама скажет «не найден»
        if any(
            lens_context.source_closed(session, project_id, r, policy)
            for r in lens_context.gate_refs(info)
        ):
            return ref
    return None


def _with_subject(op: str, args: JsonMapping, target: TargetInfo) -> JsonObject:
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
    project_id: ProjectId,
    draft: ProposalDraft,
    *,
    row: AssistSessionModel,
    turn: AssistTurnModel,
    target: TargetInfo,
    allowed_ops: Collection[str],
    known: Sequence[str],
    cfg: AssistSettings,
    now: datetime,
    policy: PrivacyPolicy,
) -> tuple[ProposalOutcome, JsonObject]:
    def refuse(
        outcome: Outcome, detail: str, dropped: tuple[str, ...] = ()
    ) -> tuple[ProposalOutcome, JsonObject]:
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
    # До preview: её ошибка («нет изменений», «нет секции») подтвердила бы закрытое содержимое.
    if (closed := _closed_arg(session, project_id, args, policy)) is not None:
        return refuse("rejected", f"{closed}: объект закрыт от LLM, предложение не создаётся")
    try:
        op = curator_ops.require(draft.op)
        diff = op.preview(session, project_id, args)
        base = op.head(session, project_id, args)
    except curator_ops.CuratorOpError as exc:
        # Отказ операции мог вызвать сам фильтр (пустой resolution, «нет изменений»).
        lost = f"; блоки без цитаты отброшены: {' | '.join(dropped)}" if dropped else ""
        return refuse("rejected", f"{exc}{lost}", dropped)
    extra: JsonObject = {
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
    project_id: ProjectId,
    *,
    row: AssistSessionModel,
    turn: AssistTurnModel,
    target: TargetInfo,
    allowed_ops: Collection[str],
    drafts: Sequence[ProposalDraft],
    cfg: AssistSettings,
    policy: PrivacyPolicy,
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
            allowed_ops=allowed_ops, known=known, cfg=cfg, now=now, policy=policy,
        )  # fmt: skip
        outcomes.append(out)
        if out.approval_id is None:
            kind, body = AssistMessageKind.ERROR, f"Предложение {out.op} не создано: {out.detail}."
            payload: JsonObject = {"code": out.outcome, "op": out.op, "retryable": False}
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
