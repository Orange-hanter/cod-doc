"""ASI-038 (RFC 37 §15.1): слабые роли решают только по ответу на вопрос.

``reader`` — по вопросу, адресованному ему (``owner``), ``responder`` — по
любому; любое другое предложение ``doc_patch`` им недоступно. Отказ приходит
до изменения статуса: approval остаётся ``pending``.
"""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import EntityKind
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.services import approval_service, question_service, request_identity, revision_service
from cod_doc.services.request_identity import AccessDeniedError, Identity
from tests.services.test_curator_ops_contract import CONTRACT_CASES, _project, _propose

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

UID = "proj-uid-1"
HANDLE = "pavel"
AUTHOR = f"human:{HANDLE}"

#: Случай → (роль, owner вопроса).
_ACTORS = {
    "reader_own": ("reader", HANDLE),
    "reader_foreign": ("reader", "кто-то-другой"),
    "responder": ("responder", None),
    "writer": ("writer", None),
}
_OPS = ("question_answer", "question_option_add", "section_patch", "task_create", "adr_create")
_WEAK_OPS = {"question_answer", "question_option_add"}


@contextlib.contextmanager
def _as_member(role: str) -> Iterator[None]:
    """Привязать владельца токена и «войти» в проект — как делает гейт."""
    identity = Identity(
        actor_uid="uid-1",
        handle=HANDLE,
        kind="human",
        token_label="laptop",
        authors={HANDLE: "human"},
        roles={UID: role},
    )
    with request_identity.bind(identity):
        request_identity.enter_project(UID, "p")
        yield


def _seed(
    session: Session, pid: ProjectId, op: str, owner: str | None
) -> tuple[str, dict[str, Any]]:
    """Предмет и предложение ``op`` от ассистента; вопрос — с заданным ``owner``."""
    case = CONTRACT_CASES[op]
    args = case.seed(session, pid)
    if "question_id" in args and owner is not None:
        question_service.update(
            session,
            project_id=pid,
            question_id=args["question_id"],
            owner=owner,
            author="human:t",
        )
    return _propose(session, pid, case, args, requested_by="agent:assist"), args


def _status(session: Session, pid: ProjectId, approval_id: str) -> str:
    approval = approval_service.get(session, pid, approval_id)
    assert approval is not None
    return approval.status


@pytest.mark.parametrize("decision", ["approve", "deny"])
@pytest.mark.parametrize("op", _OPS)
@pytest.mark.parametrize("actor", list(_ACTORS))
def test_role_matrix(engine_with_schema: Engine, actor: str, op: str, decision: str) -> None:
    role, owner = _ACTORS[actor]
    allowed = role == "writer" or (op in _WEAK_OPS and actor != "reader_foreign")
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        approval_id, _ = _seed(session, pid, op, owner)

        with _as_member(role):
            if allowed:
                approval_service.resolve(
                    session, pid, approval_id, decision=decision, resolved_by=AUTHOR
                )
            else:
                with pytest.raises(AccessDeniedError):
                    approval_service.resolve(
                        session, pid, approval_id, decision=decision, resolved_by=AUTHOR
                    )

        expected = {"approve": "approved", "deny": "denied"}[decision] if allowed else "pending"
        assert _status(session, pid, approval_id) == expected


def test_responder_resolves_question_answer(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        approval_id, args = _seed(session, pid, "question_answer", None)

        with _as_member("responder"):
            result = approval_service.resolve(
                session, pid, approval_id, decision="approve", resolved_by=AUTHOR
            )

        question = question_service.get(session, pid, args["question_id"])
        assert question is not None and question.status.value == "resolved"
        assert question.row_id is not None
        revisions = revision_service.list_for_entity(
            session, EntityKind.QUESTION, question.row_id, project_id=pid
        )
        head = next(r for r in revisions if r.revision_id == result["revision_id"])
        assert head.author == AUTHOR


def test_responder_denies_question_answer(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        approval_id, args = _seed(session, pid, "question_answer", None)

        with _as_member("responder"):
            approval_service.resolve(session, pid, approval_id, decision="deny", resolved_by=AUTHOR)

        assert _status(session, pid, approval_id) == "denied"
        question = question_service.get(session, pid, args["question_id"])
        assert question is not None and question.status.value == "open"


def test_reader_resolves_only_own_question(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        own, _ = _seed(session, pid, "question_answer", HANDLE)
        foreign, args = _seed(session, pid, "question_answer", None)

        with _as_member("reader"):
            approval_service.resolve(session, pid, own, decision="approve", resolved_by=AUTHOR)
            with pytest.raises(AccessDeniedError, match="не адресован"):
                approval_service.resolve(
                    session, pid, foreign, decision="approve", resolved_by=AUTHOR
                )

        assert _status(session, pid, own) == "approved"
        assert _status(session, pid, foreign) == "pending"
        question = question_service.get(session, pid, args["question_id"])
        assert question is not None and question.status.value == "open"


def test_responder_cannot_resolve_section_patch(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        approval_id, _ = _seed(session, pid, "section_patch", None)

        with _as_member("responder"), pytest.raises(AccessDeniedError, match="не позволяет"):
            approval_service.resolve(
                session, pid, approval_id, decision="approve", resolved_by=AUTHOR
            )

        assert _status(session, pid, approval_id) == "pending"


def test_weak_role_cannot_borrow_a_foreign_author(engine_with_schema: Engine) -> None:
    """Поблажка снимает требование к роли, но не к автору решения."""
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        approval_id, _ = _seed(session, pid, "question_answer", None)

        with _as_member("responder"), pytest.raises(AccessDeniedError, match="не принадлежит"):
            approval_service.resolve(
                session, pid, approval_id, decision="approve", resolved_by="human:dakh"
            )

        assert _status(session, pid, approval_id) == "pending"


def test_edited_args_cannot_move_a_weak_role_to_another_question(
    engine_with_schema: Engine,
) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        own, _ = _seed(session, pid, "question_answer", HANDLE)
        _, foreign_args = _seed(session, pid, "question_answer", None)

        with _as_member("reader"), pytest.raises(ValueError, match="меняют предмет"):
            approval_service.resolve(
                session,
                pid,
                own,
                decision="approve",
                resolved_by=AUTHOR,
                edited_args=foreign_args,
            )

        assert _status(session, pid, own) == "pending"
