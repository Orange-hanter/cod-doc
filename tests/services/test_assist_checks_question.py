"""ASI-078: детерминированные замечания линзы ``question``."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import DocumentStatus, DocumentType, QuestionLinkKind, QuestionRelation
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import adr_service, doc_service, question_service, search_service
from cod_doc.services.assist_service import TargetRef
from cod_doc.services.assist_service.checks import run_checks
from cod_doc.services.assist_service.lenses import resolve_target

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
TITLE = "Какую базу выбрать для хранения"


@pytest.fixture
def s(engine_with_schema: Any) -> Iterator[Session]:
    with transactional(make_session_factory(engine_with_schema)) as session:
        yield session


@pytest.fixture
def pid(s: Session, tmp_path: Any) -> int:
    p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
    s.add(p)
    s.flush()
    doc_service.create(
        s, project_id=p.row_id, doc_key="guide", title="Guide", type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE, author=AUTHOR, owner=AUTHOR, reindex=False,
    )  # fmt: skip
    return p.row_id


def _question(
    s: Session, pid: ProjectId, *, options: tuple[tuple[str, str | None], ...], link: str = "guide"
) -> str:
    q = question_service.create(
        s, project_id=pid, title=TITLE, question="?", author=AUTHOR, owner=AUTHOR,
        options=options,
    )  # fmt: skip
    question_service.link(
        s, project_id=pid, question_id=q.question_id, to_kind=QuestionLinkKind.DOCUMENT,
        to_ref=link, relation=QuestionRelation.ABOUT, author=AUTHOR,
    )  # fmt: skip
    return q.question_id


def _rules(s: Session, pid: ProjectId, qid: str) -> list[tuple[str, str | None]]:
    lens, info = resolve_target(s, pid, TargetRef("question", qid))
    return [(r.rule, r.ref) for r in run_checks(s, pid, lens, info)]


def test_clean_question_has_no_remarks(s: Session, pid: ProjectId) -> None:
    qid = _question(s, pid, options=(("A", "a"), ("B", "b")))
    assert _rules(s, pid, qid) == []


def test_option_without_body(s: Session, pid: ProjectId) -> None:
    qid = _question(s, pid, options=(("A", "a"), ("B", None)))
    assert _rules(s, pid, qid) == [("question.option_without_body", f"question:{qid}")]


def test_broken_relations(s: Session, pid: ProjectId) -> None:
    qid = _question(s, pid, options=(("A", "a"), ("B", "b")), link="docs/gone")
    assert [r for r, _ in _rules(s, pid, qid)] == ["question.broken_relations"]


def test_accepted_adr_not_linked(s: Session, pid: ProjectId) -> None:
    qid = _question(s, pid, options=(("A", "a"), ("B", "b")))
    for adr_id, status in (("ADR-001", "accepted"), ("ADR-002", "proposed")):
        adr_service.create(
            s, project_id=pid, adr_id=adr_id, title=TITLE, status=status, decision="SQLite.",
            author=AUTHOR,
        )  # fmt: skip
    search_service.ensure_index(s, pid)
    assert _rules(s, pid, qid) == [("question.accepted_adr_not_linked", "adr:ADR-001")]
    question_service.link(
        s, project_id=pid, question_id=qid, to_kind=QuestionLinkKind.ADR, to_ref="ADR-001",
        relation=QuestionRelation.ABOUT, author=AUTHOR,
    )  # fmt: skip
    assert _rules(s, pid, qid) == []
