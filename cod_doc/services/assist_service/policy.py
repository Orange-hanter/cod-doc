"""Доступ к ассистенту: уровень проекта и роль вызывающего (RFC 37 §15.1–§15.2).

Действие разрешено, если выполнены оба условия: ячейка матрицы ролей и
действующий уровень (``min(строка assist_policy, потолок узла)``). Матрица —
данные (``_MATRIX``), не ветвление. Ассистент сам ничего не пишет: ``draft``
разрешает только запрос approval.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Literal, Protocol

from cod_doc.domain.entities import AssistAccessLevel, AssistMode, AssistPolicy, AssistRequesterRole
from cod_doc.infra.models import AssistPolicyModel, ProjectModel
from cod_doc.services import activity_service, request_identity, search_service

from . import store
from .errors import AssistAccessError, AssistDisabledError

if TYPE_CHECKING:
    from collections.abc import Mapping

    from sqlalchemy.orm import Session

    from cod_doc.config import Config
    from cod_doc.domain.ids import ProjectId

__all__ = [
    "UNSET",
    "Action",
    "Allowed",
    "Caller",
    "Limits",
    "Unset",
    "allowed_ops",
    "authorize",
    "caller_for_read",
    "caller_from_request",
    "effective_limits",
    "policy_get",
    "policy_set",
]

Action = Literal["view", "gaps", "turn", "context", "cancel", "resolve", "close", "policy"]

_LEVELS: Final = (AssistAccessLevel.OFF, AssistAccessLevel.READ, AssistAccessLevel.DRAFT)
_LOCAL: Final = AssistRequesterRole.LOCAL
_WEAK: Final = (request_identity.ROLE_READER, request_identity.ROLE_RESPONDER)
_ANSWER_OP: Final = "question_answer"
_EVENT_KIND: Final = "assist.policy_changed"
_LIMIT_FIELDS: Final = ("tokens_per_turn", "tokens_per_day", "tokens_per_member_day")


class Unset(enum.Enum):
    """«Не менять» — отличить от ``None`` («сбросить на значение узла»)."""

    UNSET = enum.auto()


UNSET: Final = Unset.UNSET


class _LensLike(Protocol):
    """Нужное политике от линзы (``assist_service.lenses.Lens``)."""

    @property
    def name(self) -> str: ...
    @property
    def turn_access(self) -> str: ...
    @property
    def ops(self) -> Mapping[str, tuple[str, ...]]: ...


@dataclass(frozen=True, slots=True)
class Caller:
    author: str  # 'human:dakh' | 'agent:claude'
    role: str | None  # None — локальный вызов без привязки (оператор узла)
    handles: frozenset[str]  # handle владельца токена и его агентов; пусто у локального
    #: Ключ суточной квоты участника: у привязанного запроса — владелец токена (все его
    #: ``author`` делят один счёт), у локального вызова — ``author``.
    member: str | None = None

    @property
    def spend_actor(self) -> str:
        return self.member or self.author


@dataclass(frozen=True, slots=True)
class Allowed:
    level: AssistAccessLevel
    ops: tuple[str, ...]  # операции, которые можно отдать модели в этом ходе
    requester_role: AssistRequesterRole  # для assist_turn.requester_role


@dataclass(frozen=True, slots=True)
class Limits:
    tokens_per_turn: int
    tokens_per_day: int
    tokens_per_member_day: int


class Rule(enum.Enum):
    ALLOW = enum.auto()
    DENY = enum.auto()
    QUESTION_ONLY = enum.auto()  # линза с turn_access == "question"
    OWN_QUESTION = enum.auto()  # то же и вопрос адресован вызывающему
    OWN_TURN = enum.auto()  # ход (или сессия) начат вызывающим


_A, _D, _Q, _OQ, _OT = Rule.ALLOW, Rule.DENY, Rule.QUESTION_ONLY, Rule.OWN_QUESTION, Rule.OWN_TURN
#: Столбцы: reader, responder, writer, admin, local (§15.1).
_ROLE_COLUMNS: Final = ("reader", "responder", "writer", "admin", _LOCAL)
_ROWS: Final[Mapping[str, tuple[Rule, Rule, Rule, Rule, Rule]]] = {
    "view": (_A, _A, _A, _A, _A),
    "turn.discuss": (_OQ, _Q, _A, _A, _A),
    "turn.check": (_D, _Q, _A, _A, _A),
    "turn.generate": (_OQ, _Q, _A, _A, _A),
    "context": (_OT, _OT, _A, _A, _A),
    "cancel": (_OT, _OT, _OT, _A, _A),
    "close": (_D, _OT, _A, _A, _A),
    "policy": (_D, _D, _D, _A, _A),
}
_MATRIX: Final[Mapping[tuple[str, str], Rule]] = {
    (row, role): rule
    for row, rules in _ROWS.items()
    for role, rule in zip(_ROLE_COLUMNS, rules, strict=True)
}
#: ``gaps`` и ``resolve`` решают те же ячейки, что ``view`` (resolve — ещё
#: ``check_write``/``check_question_answer`` в запросе применившего).
_ROW_OF: Final[Mapping[str, str]] = {"gaps": "view", "resolve": "view"}
_REQUIRED_ON_DENY: Final = {
    Rule.DENY: "writer",
    Rule.QUESTION_ONLY: "question-lens",
    Rule.OWN_QUESTION: "question-owner",
    Rule.OWN_TURN: "own-turn",
}


def _level_index(level: AssistAccessLevel) -> int:
    return _LEVELS.index(level)


def _effective(row: AssistAccessLevel, cfg: Config) -> AssistAccessLevel:
    node = AssistAccessLevel(cfg.assist.max_access_level)
    return min(row, node, key=_level_index)


def policy_get(session: Session, project_id: ProjectId, *, cfg: Config) -> AssistPolicy:
    """Политика проекта; строки нет — ``read`` (RFC 37 §15.2)."""
    model = session.get(AssistPolicyModel, project_id)
    policy = (
        store.to_policy(model)
        if model is not None
        else AssistPolicy(project_id, AssistAccessLevel.READ, "system", None)
    )
    return replace(policy, effective_level=_effective(policy.access_level, cfg))


def effective_limits(policy: AssistPolicy, cfg: Config, *, weak_role: bool) -> Limits:
    """NULL в строке — значение узла; суточная квота участника слабой роли — своя."""
    budget = cfg.assist.budget
    node_member = budget.tokens_per_member_day_weak if weak_role else budget.tokens_per_member_day
    return Limits(
        tokens_per_turn=policy.tokens_per_turn or budget.tokens_per_turn,
        tokens_per_day=policy.tokens_per_day or budget.tokens_per_day,
        tokens_per_member_day=policy.tokens_per_member_day or node_member,
    )


def caller_from_request(author: str) -> Caller:
    """Вызывающий из контекста запроса; ``author`` обязан принадлежать токену (SYNC-202)."""
    request_identity.check_author(author)
    return _bound_caller(author)


def caller_for_read() -> Caller:
    """Вызывающий для чтения: автор не нужен, чтение решает только роль и уровень."""
    return _bound_caller("system")


def _bound_caller(author: str) -> Caller:
    identity = request_identity.current()
    role = request_identity.current_role()
    if identity is not None and role is None:
        # Есть токен, но нет роли в проекте (не вошёл / не участник): это отказ, а не
        # локальный оператор. Роль local — только для вызова вовсе без привязки.
        raise AssistAccessError("project-role")
    handles = frozenset(identity.authors) if identity is not None else frozenset()
    member = f"member:{identity.actor_uid}" if identity is not None else None
    return Caller(author, role, handles, member)


def _rule_holds(
    rule: Rule,
    caller: Caller,
    lens: _LensLike | None,
    question_owner: str | None,
    requested_by: str | None,
) -> bool:
    if rule is Rule.ALLOW:
        return True
    if rule is Rule.OWN_TURN:
        _, handle = request_identity.split_author(requested_by)
        return bool(handle) and handle in caller.handles
    question = lens is not None and lens.turn_access == "question"
    if rule is Rule.QUESTION_ONLY:
        return question
    if rule is Rule.OWN_QUESTION:
        return question and bool(question_owner) and question_owner in caller.handles
    return False


def allowed_ops(lens: _LensLike | None, mode: AssistMode | None, role: str) -> tuple[str, ...]:
    """Операции хода: ``Lens.ops[mode]``, у слабой роли — только ответ на вопрос."""
    if lens is None or mode is not AssistMode.GENERATE:
        return ()
    ops = tuple(lens.ops[mode.value])
    return tuple(op for op in ops if op == _ANSWER_OP) if role in _WEAK else ops


def authorize(
    session: Session,
    project_id: ProjectId,
    *,
    caller: Caller,
    action: Action,
    lens: _LensLike | None = None,
    mode: AssistMode | None = None,
    question_owner: str | None = None,
    turn_requested_by: str | None = None,
    cfg: Config,
) -> Allowed:
    """Пустить ``caller`` к ``action`` или бросить ``AssistDisabledError``/``AssistAccessError``.

    ``turn_requested_by`` — автор хода (``context``, ``cancel``) или сессии (``close``).
    """
    level = policy_get(session, project_id, cfg=cfg).effective_level or AssistAccessLevel.READ
    if action != "policy" and level is AssistAccessLevel.OFF:
        raise AssistDisabledError
    row = _ROW_OF.get(action, action)
    if action == "turn":
        if lens is None or mode is None:
            raise ValueError("turn: нужны lens и mode")
        row = f"turn.{mode.value}"
    if caller.role is None and request_identity.current() is not None:
        # Caller без роли при живой привязке — собран мимо caller_from_request: fail-closed.
        raise AssistAccessError("project-role")
    role = AssistRequesterRole(caller.role) if caller.role else _LOCAL
    rule = _MATRIX[(row, role)]
    if not _rule_holds(rule, caller, lens, question_owner, turn_requested_by):
        raise AssistAccessError("admin" if action == "policy" else _REQUIRED_ON_DENY[rule])
    needed = AssistAccessLevel.DRAFT if row == "turn.generate" else AssistAccessLevel.READ
    if action != "policy" and _level_index(level) < _level_index(needed):
        raise AssistAccessError(needed.value)
    if action == "turn" and lens is not None and mode is not None:
        # Вторая линия, если Caller собран неверно: роль берётся из привязки запроса.
        request_identity.check_assist_turn(
            lens=lens.name, mode=mode.value, question_owner=question_owner
        )
    return Allowed(level, allowed_ops(lens, mode, role), role)


def _limit(name: str, value: int | None) -> int | None:
    if value is not None and (type(value) is not int or value <= 0):
        raise ValueError(f"{name}: нужно положительное целое или None")
    return value


def _snapshot(policy: AssistPolicy) -> dict[str, str | int | None]:
    return {"access_level": policy.access_level.value} | {
        f: getattr(policy, f) for f in _LIMIT_FIELDS
    }


def policy_set(
    session: Session,
    project_id: ProjectId,
    *,
    caller: Caller,
    access_level: AssistAccessLevel | None = None,
    tokens_per_turn: int | Unset | None = UNSET,
    tokens_per_day: int | Unset | None = UNSET,
    tokens_per_member_day: int | Unset | None = UNSET,
    cfg: Config,
) -> AssistPolicy:
    """Сменить уровень и лимиты проекта (admin); ``None`` у лимита — сбросить на значение узла."""
    authorize(session, project_id, caller=caller, action="policy", cfg=cfg)
    before = policy_get(session, project_id, cfg=cfg)
    given = {
        "tokens_per_turn": tokens_per_turn,
        "tokens_per_day": tokens_per_day,
        "tokens_per_member_day": tokens_per_member_day,
    }
    values: dict[str, AssistAccessLevel | int | None] = {
        k: _limit(k, v) for k, v in given.items() if not isinstance(v, Unset)
    }
    if access_level is not None:
        values["access_level"] = AssistAccessLevel(access_level)
    old = _snapshot(before)
    values = {k: v for k, v in values.items() if v != old[k]}
    if not values:
        return before
    store.upsert_policy(
        session, project_id, values=values, changed_by=caller.author, now=datetime.now(UTC)
    )
    after = policy_get(session, project_id, cfg=cfg)
    project = session.get(ProjectModel, project_id)
    assert project is not None
    activity_service.emit_for_write(
        session,
        project_id,
        _EVENT_KIND,
        caller.author,
        scope_kind="project",
        scope_id=project.slug,
        payload={"from": old, "to": _snapshot(after)},
        summary=f"Ассистент: политика {project.slug} изменена",
    )
    was_off = before.effective_level is AssistAccessLevel.OFF
    is_off = after.effective_level is AssistAccessLevel.OFF
    if is_off and not was_off:
        store.request_cancel_active(session, project_id)
        search_service.unindex_assist_project(session, project_id)
    elif was_off and not is_off:
        search_service.reindex_assist_project(
            session, project_id, assist_level=after.effective_level
        )
    if values.get("access_level") == AssistAccessLevel.OFF:
        store.request_cancel_active(session, project_id)
    return after
