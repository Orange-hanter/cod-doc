"""ASI-034: операции CURATOR_OPS над вопросами."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from cod_doc.domain.entities import QuestionLinkKind, QuestionStatus
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import question_service
from cod_doc.services.curator_ops import CURATOR_OPS, ApplyContext, CuratorOpError

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

_CTX = ApplyContext()


@pytest.fixture
def ctx(engine_with_schema: Engine) -> Iterator[tuple[Session, int]]:
    with transactional(make_session_factory(engine_with_schema)) as session:
        now = datetime.now(UTC)
        project = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
        project.created = project.updated = now
        session.add(project)
        session.flush()
        yield session, project.row_id


def _open(session: Session, pid: ProjectId) -> str:
    return question_service.create(
        session,
        project_id=pid,
        title="T",
        question="Q?",
        author="human:t",
        options=[("A", None)],
    ).question_id


def test_question_create_links_subject(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    args = {"title": "Куда?", "question": "Куда?", "about": ["document:guide"]}
    op = CURATOR_OPS["question_create"]
    assert op.preview(session, pid, args).strip()

    result = op.apply(session, pid, args, "human:dakh", _CTX)

    linked = question_service.linked_questions(
        session, pid, target_kind=QuestionLinkKind.DOCUMENT, target_ref="guide"
    )
    assert [q["question_id"] for q in linked] == [result["question_id"]]


def test_question_create_rejects_unknown_ref_kind(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    args = {"title": "T", "question": "Q", "about": ["plan:x"]}
    with pytest.raises(CuratorOpError):
        CURATOR_OPS["question_create"].preview(session, pid, args)


@pytest.mark.parametrize("field", ["priority", "title"])
def test_question_update_rejects_field_outside_allowlist(
    ctx: tuple[Session, ProjectId], field: str
) -> None:
    session, pid = ctx
    args = {"question_id": _open(session, pid), field: "high"}
    with pytest.raises(CuratorOpError):
        CURATOR_OPS["question_update"].preview(session, pid, args)


def test_question_update_needs_a_change(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    args = {"question_id": _open(session, pid), "question": "Q?"}
    with pytest.raises(CuratorOpError):
        CURATOR_OPS["question_update"].preview(session, pid, args)


def test_question_answer_requires_open_question(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    qid = _open(session, pid)
    question_service.resolve(
        session, project_id=pid, question_id=qid, resolution="уже", author="human:t"
    )
    args = {"question_id": qid, "resolution": "ещё раз"}
    op = CURATOR_OPS["question_answer"]
    with pytest.raises(CuratorOpError):
        op.preview(session, pid, args)
    with pytest.raises(CuratorOpError):  # QuestionStateError из сервиса
        op.apply(session, pid, args, "human:dakh", _CTX)


def test_question_answer_needs_resolution_or_option(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    with pytest.raises(CuratorOpError):
        CURATOR_OPS["question_answer"].preview(session, pid, {"question_id": _open(session, pid)})


def test_question_answer_resolves_with_option(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    qid = _open(session, pid)
    CURATOR_OPS["question_answer"].apply(
        session, pid, {"question_id": qid, "chosen_option": 1}, "human:dakh", _CTX
    )
    got = question_service.get(session, pid, qid)
    assert got is not None and got.status is QuestionStatus.RESOLVED


def test_question_option_update_unknown_position(ctx: tuple[Session, ProjectId]) -> None:
    session, pid = ctx
    args = {"question_id": _open(session, pid), "position": 9, "title": "X"}
    with pytest.raises(CuratorOpError):
        CURATOR_OPS["question_option_update"].preview(session, pid, args)
