"""ASI-013: политика доступа ассистента (RFC 37 §15.1–§15.2).

Таблица ожиданий записана данными: код политики её не порождает.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func, select

from cod_doc.config import Config
from cod_doc.domain.entities import AssistAccessLevel as L
from cod_doc.domain.entities import AssistMode, AssistRequesterRole
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel, AssistPolicyModel, ProjectModel
from cod_doc.services import request_identity
from cod_doc.services.assist_service import AssistAccessError, AssistDisabledError, store
from cod_doc.services.assist_service import policy as pol
from cod_doc.services.assist_service.policy import Allowed, Caller
from cod_doc.services.request_identity import AccessDeniedError, Identity
from tests._json import as_json

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

UID = "proj-uid-pol"
NOW = datetime(2026, 12, 2, tzinfo=UTC)


@dataclass(frozen=True)
class FakeLens:
    name: str
    turn_access: str
    ops: dict[str, tuple[str, ...]]


QUESTION = FakeLens(
    "question",
    "question",
    {"discuss": (), "check": (), "generate": ("question_update", "question_answer")},
)
DOCUMENT = FakeLens(
    "document", "writer", {"discuss": (), "check": (), "generate": ("section_patch",)}
)

# Ячейки по порядку: (question, свой) (question, чужой) (document, свой) (document, чужой).
# "-" отказ; "r" — разрешено с уровня read; "d" — только на уровне draft.
CELLS = [(QUESTION, True), (QUESTION, False), (DOCUMENT, True), (DOCUMENT, False)]
TURN_TABLE: dict[tuple[str, str | None], str] = {
    ("discuss", "reader"): "r---",
    ("discuss", "responder"): "rr--",
    ("discuss", "writer"): "rrrr",
    ("discuss", "admin"): "rrrr",
    ("discuss", None): "rrrr",
    ("check", "reader"): "----",
    ("check", "responder"): "rr--",
    ("check", "writer"): "rrrr",
    ("check", "admin"): "rrrr",
    ("check", None): "rrrr",
    ("generate", "reader"): "d---",
    ("generate", "responder"): "dd--",
    ("generate", "writer"): "dddd",
    ("generate", "admin"): "dddd",
    ("generate", None): "dddd",
}
LEVELS = (L.OFF, L.READ, L.DRAFT)

# (action, role, turn_requested_by) -> разрешено на уровне read; уровень off закрывает всё.
OTHER_TABLE: list[tuple[str, str | None, str | None, bool]] = [
    ("view", "reader", None, True),
    ("gaps", "responder", None, True),
    ("resolve", "reader", None, True),
    ("context", "reader", "human:alice", True),
    ("context", "reader", "human:bob", False),
    ("context", "responder", "human:bob", False),
    ("context", "writer", "human:bob", True),
    ("cancel", "reader", "human:alice", True),
    ("cancel", "reader", "human:bob", False),
    ("cancel", "writer", "human:bob", False),
    ("cancel", "writer", "agent:alice/bot", True),
    ("cancel", "admin", "human:bob", True),
    ("cancel", None, "human:bob", True),
    ("close", "reader", "human:alice", False),
    ("close", "responder", "human:alice", True),
    ("close", "responder", "human:bob", False),
    ("close", "writer", "human:bob", True),
    ("policy", "writer", None, False),
    ("policy", "responder", None, False),
    ("policy", "admin", None, True),
    ("policy", None, None, True),
]


def _caller(role: str | None) -> Caller:
    if role is None:
        return Caller(author="human:alice", role=None, handles=frozenset())
    return Caller(author="human:alice", role=role, handles=frozenset({"alice", "alice/bot"}))


@pytest.fixture
def factory(engine_with_schema):
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Path) -> int:
    with transactional(factory) as s:
        proj = ProjectModel(uid=UID, slug="pol", title="P", root_path=str(tmp_path), config_json={})
        s.add(proj)
        s.flush()
        return proj.row_id


def _cfg(max_level: str = "draft") -> Config:
    cfg = Config()
    cfg.assist.max_access_level = max_level  # type: ignore[assignment]
    return cfg


def _set_level(session: Session, pid: ProjectId, level: L) -> None:
    session.add(AssistPolicyModel(project_id=pid, access_level=level.value, changed_by="x"))
    session.flush()


def _turn_cases() -> list[tuple[str, str | None, L, int, str]]:
    return [
        (mode, role, level, idx, cells[idx])
        for (mode, role), cells in TURN_TABLE.items()
        for idx in range(len(CELLS))
        for level in LEVELS
    ]


@pytest.mark.parametrize(("mode", "role", "level", "idx", "cell"), _turn_cases())
def test_matrix_cell(
    factory: sessionmaker[Session],
    pid: ProjectId,
    mode: str,
    role: str | None,
    level: L,
    idx: int,
    cell: str,
) -> None:
    lens, owned = CELLS[idx]
    kwargs = {
        "caller": _caller(role),
        "action": "turn",
        "lens": lens,
        "mode": AssistMode(mode),
        "question_owner": "alice" if owned else "bob",
        "cfg": _cfg(),
    }
    with transactional(factory) as s:
        _set_level(s, pid, level)
        if level is L.OFF:
            with pytest.raises(AssistDisabledError):
                pol.authorize(s, pid, **kwargs)  # type: ignore[arg-type]
        elif cell == "-" or (cell == "d" and level is L.READ):
            with pytest.raises(AssistAccessError):
                pol.authorize(s, pid, **kwargs)  # type: ignore[arg-type]
        else:
            got = pol.authorize(s, pid, **kwargs)  # type: ignore[arg-type]
            assert isinstance(got, Allowed)
            assert got.level is level
            if mode != "generate":
                assert got.ops == ()
            elif role in ("reader", "responder"):
                assert got.ops == ("question_answer",)
            else:
                assert got.ops == lens.ops["generate"]
            assert got.requester_role == (role or "local")


@pytest.mark.parametrize(("action", "role", "by", "ok"), OTHER_TABLE)
def test_other_actions(
    factory: sessionmaker[Session],
    pid: ProjectId,
    action: str,
    role: str | None,
    by: str | None,
    ok: bool,
) -> None:
    kwargs = {"caller": _caller(role), "action": action, "turn_requested_by": by, "cfg": _cfg()}
    with transactional(factory) as s:
        _set_level(s, pid, L.READ)
        if ok:
            pol.authorize(s, pid, **kwargs)  # type: ignore[arg-type]
        else:
            with pytest.raises(AssistAccessError):
                pol.authorize(s, pid, **kwargs)  # type: ignore[arg-type]
    with transactional(factory) as s:
        s.get(AssistPolicyModel, pid).access_level = "off"  # type: ignore[union-attr]
        if action == "policy" and ok:
            pol.authorize(s, pid, **kwargs)  # type: ignore[arg-type]
        elif action != "policy":
            with pytest.raises(AssistDisabledError):
                pol.authorize(s, pid, **kwargs)  # type: ignore[arg-type]


def test_reader_foreign_question_denied(factory: sessionmaker[Session], pid: ProjectId) -> None:
    with transactional(factory) as s, pytest.raises(AssistAccessError) as ei:
        pol.authorize(
            s,
            pid,
            caller=_caller("reader"),
            action="turn",
            lens=QUESTION,
            mode=AssistMode.DISCUSS,
            question_owner="bob",
            cfg=_cfg(),
        )
    assert ei.value.required == "question-owner"


def test_generate_requires_draft(factory: sessionmaker[Session], pid: ProjectId) -> None:
    kw = {"caller": _caller("writer"), "lens": QUESTION, "cfg": _cfg(), "action": "turn"}
    with transactional(factory) as s:
        _set_level(s, pid, L.READ)
        with pytest.raises(AssistAccessError) as ei:
            pol.authorize(s, pid, mode=AssistMode.GENERATE, **kw)  # type: ignore[arg-type]
        assert ei.value.required == "draft"
        assert pol.authorize(s, pid, mode=AssistMode.DISCUSS, **kw).ops == ()  # type: ignore[arg-type]


def test_weak_roles_get_only_question_answer(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    with transactional(factory) as s:
        _set_level(s, pid, L.DRAFT)
        for role in ("responder", "reader"):
            got = pol.authorize(
                s,
                pid,
                caller=_caller(role),
                action="turn",
                lens=QUESTION,
                mode=AssistMode.GENERATE,
                question_owner="alice",
                cfg=_cfg(),
            )
            assert got.ops == ("question_answer",)


def test_effective_level_is_min_of_policy_and_node(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    with transactional(factory) as s:
        assert pol.policy_get(s, pid, cfg=_cfg("draft")).effective_level is L.READ
        _set_level(s, pid, L.DRAFT)
        assert pol.policy_get(s, pid, cfg=_cfg("read")).effective_level is L.READ
        assert pol.policy_get(s, pid, cfg=_cfg("draft")).effective_level is L.DRAFT
        assert pol.policy_get(s, pid, cfg=_cfg("off")).effective_level is L.OFF


def test_no_row_defaults_to_read(factory: sessionmaker[Session], pid: ProjectId) -> None:
    with transactional(factory) as s:
        p = pol.policy_get(s, pid, cfg=_cfg())
    assert (p.access_level, p.changed_by, p.changed_at) == (L.READ, "system", None)


def test_effective_limits_weak_role_uses_weak_member_budget(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    cfg = _cfg()
    with transactional(factory) as s:
        row = pol.policy_get(s, pid, cfg=cfg)
    assert pol.effective_limits(row, cfg, weak_role=True).tokens_per_member_day == 300_000
    assert pol.effective_limits(row, cfg, weak_role=False).tokens_per_member_day == 1_000_000


@contextlib.contextmanager
def _member(role: str) -> Iterator[None]:
    identity = Identity(
        actor_uid="uid-alice",
        handle="alice",
        kind="human",
        token_label="t",
        authors={"alice": "human"},
        roles={UID: role},
    )
    with request_identity.bind(identity):
        request_identity.enter_project(UID, "pol")
        yield


def test_policy_set_requires_admin_and_emits_event(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    with _member("writer"), transactional(factory) as s:
        caller = pol.caller_from_request("human:alice")
        with pytest.raises(AssistAccessError) as ei:
            pol.policy_set(s, pid, caller=caller, access_level=L.DRAFT, cfg=_cfg())
        assert ei.value.required == "admin"
    with transactional(factory) as s:
        assert s.scalar(select(func.count()).select_from(AssistPolicyModel)) == 0
    with _member("admin"), transactional(factory) as s:
        caller = pol.caller_from_request("human:alice")
        got = pol.policy_set(
            s, pid, caller=caller, access_level=L.DRAFT, tokens_per_turn=5000, cfg=_cfg()
        )
        assert got.access_level is L.DRAFT
        assert got.changed_by == "human:alice"
    with transactional(factory) as s:
        row = s.get(AssistPolicyModel, pid)
        assert row is not None
        assert (row.access_level, row.tokens_per_turn) == ("draft", 5000)
        events = list(
            s.scalars(
                select(ActivityEventModel).where(ActivityEventModel.kind == "assist.policy_changed")
            )
        )
        assert len(events) == 1
        ev = events[0]
        assert (ev.actor_id, ev.actor_kind, ev.scope_kind) == ("human:alice", "human", "project")
        assert as_json(ev.payload)["from"]["access_level"] == "read"
        assert as_json(ev.payload)["to"]["access_level"] == "draft"
        assert as_json(ev.payload)["to"]["tokens_per_turn"] == 5000


def test_policy_set_without_changes_writes_nothing(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    with transactional(factory) as s:
        pol.policy_set(s, pid, caller=_caller(None), access_level=L.READ, cfg=_cfg())
        assert s.get(AssistPolicyModel, pid) is None
        assert s.scalar(select(func.count()).select_from(ActivityEventModel)) == 0


def test_policy_set_none_resets_limit_unset_keeps_it(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    local = _caller(None)
    with transactional(factory) as s:
        pol.policy_set(s, pid, caller=local, tokens_per_day=7, cfg=_cfg())
        pol.policy_set(s, pid, caller=local, access_level=L.DRAFT, cfg=_cfg())
        assert pol.policy_get(s, pid, cfg=_cfg()).tokens_per_day == 7
        pol.policy_set(s, pid, caller=local, tokens_per_day=None, cfg=_cfg())
        assert pol.policy_get(s, pid, cfg=_cfg()).tokens_per_day is None
        with pytest.raises(ValueError, match="tokens_per_day"):
            pol.policy_set(s, pid, caller=local, tokens_per_day=0, cfg=_cfg())


def test_policy_set_off_requests_cancel_of_active_turns(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    with transactional(factory) as s:
        sess = store.create_session(
            s, pid, kind="adr", ref="ADR-1", uid=None, lens="adr", author="human:a",
            title="t", context=[], now=NOW,
        )  # fmt: skip
        turn = store.create_turn(
            s, sess, mode="discuss", requested_by="human:a", spend_actor="human:a", requester_role=AssistRequesterRole.WRITER,
            protocol="tools", model=None, lite_model=None, now=NOW,
        )  # fmt: skip
        assert turn.cancel_requested is False
        pol.policy_set(s, pid, caller=_caller(None), access_level=L.OFF, cfg=_cfg())
        s.refresh(turn)
        assert turn.cancel_requested is True


def test_author_must_belong_to_token() -> None:
    with _member("admin"):
        with pytest.raises(AccessDeniedError, match="SYNC-202"):
            pol.caller_from_request("human:bob")
        c = pol.caller_from_request("human:alice")
        assert (c.role, c.handles) == ("admin", frozenset({"alice"}))


def test_bound_token_without_project_role_is_denied(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    """Ревью безопасности: токен без роли в проекте — отказ, а не локальный оператор."""
    identity = Identity(
        actor_uid="uid-alice",
        handle="alice",
        kind="human",
        token_label="t",
        authors={"alice": "human"},
        roles={},
    )
    with request_identity.bind(identity):
        with pytest.raises(AssistAccessError) as ei:
            pol.caller_from_request("human:alice")
        assert ei.value.required == "project-role"
        # Caller, собранный мимо caller_from_request, тоже не получает роль local.
        with transactional(factory) as s, pytest.raises(AssistAccessError):
            pol.policy_set(s, pid, caller=_caller(None), access_level=L.OFF, cfg=_cfg())


def test_caller_from_request_local() -> None:
    c = pol.caller_from_request("human:dakh")
    assert (c.role, c.handles) == (None, frozenset())
