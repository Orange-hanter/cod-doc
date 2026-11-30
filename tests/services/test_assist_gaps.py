"""ASI-016: детерминированные правила пробелов линз question и document."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func, select, update

from cod_doc.domain.entities import (
    DocumentStatus,
    DocumentType,
    QuestionLinkKind,
    QuestionRelation,
)
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import Base, FindingModel, OpenQuestionModel, ProjectModel
from cod_doc.services import doc_service, projection_service, question_service
from cod_doc.services.assist_service import TargetRef, gaps
from cod_doc.services.assist_service.gaps import (
    MIN_CONTEXT_CHARS,
    MIN_SECTION_CHARS,
    STALE_DAYS,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

AUTHOR = "human:test"
LONG = "x" * (MIN_CONTEXT_CHARS + 1)


@pytest.fixture
def factory(engine_with_schema: Engine):  # type: ignore[no-untyped-def]
    return make_session_factory(engine_with_schema)


def _project(s: Session) -> int:
    p = ProjectModel(slug="g", title="G", root_path="/nonexistent-root", config_json={})
    s.add(p)
    s.flush()
    return p.row_id


def _doc(s: Session, pid: int, key: str = "docs/billing", body: str = "x" * 200) -> None:
    doc = doc_service.create(
        s,
        project_id=pid,
        doc_key=key,
        title="Billing",
        type=DocumentType.MODULE_SPEC,
        status=DocumentStatus.ACTIVE,
        author=AUTHOR,
        path=f"{key}.md",
        owner="core",
    )
    assert doc.row_id is not None
    doc_service.add_section(
        s,
        project_id=pid,
        document_id=doc.row_id,
        anchor="main",
        heading="Main",
        level=2,
        position=0,
        body=body,
        author=AUTHOR,
    )


def _question(  # type: ignore[no-untyped-def]
    s: Session,
    pid: int,
    *,
    owner: str | None = "dakh",
    options: tuple[tuple[str, str | None], ...] = (("A", "a"), ("B", "b")),
    context: str | None = LONG,
    link: str | None = "docs/billing",
):
    q = question_service.create(
        s,
        project_id=pid,
        title="Какой провайдер?",
        question="ЮKassa или CloudPayments?",
        author=AUTHOR,
        owner=owner,
        options=options,
        context=context,
    )
    if link is not None:
        question_service.link(
            s,
            project_id=pid,
            question_id=q.question_id,
            to_kind=QuestionLinkKind.DOCUMENT,
            to_ref=link,
            relation=QuestionRelation.ABOUT,
            author=AUTHOR,
        )
    return q


def _rules(s: Session, pid: int, ref: str, kind: str = "question") -> list[str]:
    return [g.rule for g in gaps(s, pid, TargetRef(kind=kind, ref=ref)).gaps]


def test_question_without_owner_and_options_has_both_gaps(factory) -> None:  # type: ignore[no-untyped-def]
    with transactional(factory) as s:
        pid = _project(s)
        _doc(s, pid)
        q = _question(s, pid, owner=None, options=())
        card = gaps(s, pid, TargetRef(kind="question", ref=q.question_id))
    assert card.lens == "question"
    assert {"question.no_owner", "question.no_options"} <= {g.rule for g in card.gaps}


def test_question_gap_rules(factory) -> None:  # type: ignore[no-untyped-def]
    with transactional(factory) as s:
        pid = _project(s)
        _doc(s, pid)
        full = _question(s, pid)
        assert _rules(s, pid, full.question_id) == []

        single = _question(s, pid, options=(("A", "a"),))
        assert _rules(s, pid, single.question_id) == ["question.single_option"]

        nobody = _question(s, pid, options=(("A", "a"), ("B", None)))
        card = gaps(s, pid, TargetRef(kind="question", ref=nobody.question_id))
        assert [(g.rule, g.ref) for g in card.gaps] == [("question.option_without_body", "2")]

        short = _question(s, pid, context="коротко")
        assert _rules(s, pid, short.question_id) == ["question.no_context"]

        nolinks = _question(s, pid, link=None)
        assert _rules(s, pid, nolinks.question_id) == ["question.no_links"]

        broken = _question(s, pid, link="docs/gone")
        question_service.verify_links(s, project_id=pid, question_id=broken.question_id)
        assert "question.broken_links" in _rules(s, pid, broken.question_id)

        old = _question(s, pid)
        s.execute(
            update(OpenQuestionModel)
            .where(OpenQuestionModel.question_id == old.question_id)
            .values(last_updated=datetime.now(UTC) - timedelta(days=STALE_DAYS + 1))
        )
        s.expire_all()
        assert _rules(s, pid, old.question_id) == ["question.stale"]


def test_document_gap_rules(factory, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    def drift(status: projection_service.DriftStatus) -> None:
        monkeypatch.setattr(
            projection_service, "detect_drift", lambda *_a, **_k: SimpleNamespace(status=status)
        )

    with transactional(factory) as s:
        pid = _project(s)
        _doc(s, pid, "docs/ok")
        _doc(s, pid, "docs/short", body="x" * (MIN_SECTION_CHARS - 1))
        drift(projection_service.DriftStatus.IN_SYNC)
        assert _rules(s, pid, "docs/ok", "document") == []
        card = gaps(s, pid, TargetRef(kind="document", ref="docs/short"))
        assert [(g.rule, g.ref) for g in card.gaps] == [
            ("document.short_section", "docs/short#main")
        ]

        s.add(
            FindingModel(
                project_id=pid,
                finding_uid="f1",
                source="ai_review",
                fingerprint="fp",
                severity="warn",
                title="t",
                path="docs/ok.md",
                status="open",
            )
        )
        s.flush()
        assert _rules(s, pid, "docs/ok", "document") == ["document.open_findings"]

        for status in (
            projection_service.DriftStatus.EDITED_IN_PLACE,
            projection_service.DriftStatus.CONFLICT,
        ):
            drift(status)
            assert "document.drift" in _rules(s, pid, "docs/ok", "document")

        def boom(*_a: object, **_k: object) -> None:
            raise OSError("no root")

        monkeypatch.setattr(projection_service, "detect_drift", boom)
        assert "document.drift" not in _rules(s, pid, "docs/ok", "document")


def test_gaps_makes_no_llm_calls_and_no_writes(factory) -> None:  # type: ignore[no-untyped-def]
    def counts(s: Session) -> dict[str, int]:
        return {
            t.name: s.scalar(select(func.count()).select_from(t)) or 0
            for t in Base.metadata.sorted_tables
        }

    with transactional(factory) as s:
        pid = _project(s)
        _doc(s, pid)
        q = _question(s, pid, owner=None, options=())
        s.flush()
        before = counts(s)
        gaps(s, pid, TargetRef(kind="question", ref=q.question_id))
        gaps(s, pid, TargetRef(kind="document", ref="docs/billing"))
        assert counts(s) == before
