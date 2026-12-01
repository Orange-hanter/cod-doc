"""ASI-016: разбор и разрешение предмета ассистента."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from cod_doc.domain.entities import EntityKind
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import OpenQuestionModel, ProjectModel
from cod_doc.services import question_service, revision_service
from cod_doc.services.assist_service import AssistTargetError
from cod_doc.services.assist_service.lenses import (
    SELECTION_MAX_CHARS,
    TargetInfo,
    TargetRef,
    lens_for,
    resolve_target,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine


def test_resolve_target(engine_with_schema: Engine) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as s:
        p = ProjectModel(slug="l", title="L", root_path="/tmp", config_json={})
        s.add(p)
        s.flush()
        q = question_service.create(
            s, project_id=p.row_id, title="T", question="Q?", author="human:a", question_id="Q-001"
        )
        row = s.query(OpenQuestionModel).filter_by(question_id="Q-001").one()
        head = revision_service.head_for_entity(
            s, EntityKind.QUESTION, row.row_id, project_id=p.row_id
        )
        assert head is not None
        lens, info = resolve_target(s, p.row_id, TargetRef.parse("question:Q-001"))
        assert lens.name == "question"
        assert info == TargetInfo(
            kind="question",
            ref="Q-001",
            uid=row.uid,
            title=q.title,
            head_revision=head,
            graph_ref="question:Q-001",
            state="open",
        )
        with pytest.raises(AssistTargetError):
            resolve_target(s, p.row_id, TargetRef.parse("question:Q-404"))
        with pytest.raises(AssistTargetError) as exc:
            resolve_target(s, p.row_id, TargetRef.parse("revision:r1"))  # вид без линзы
        assert "question" in str(exc.value)
        assert "document" in str(exc.value)


def test_parse_target_ref() -> None:
    assert TargetRef.parse("document:adr/ADR-001") == TargetRef("document", "adr/ADR-001")
    t = TargetRef.parse("section:key#anchor")
    assert (t.kind, t.ref, t.anchor) == ("section", "key", "anchor")
    assert TargetRef.parse("project") == TargetRef("project", "")
    with pytest.raises(AssistTargetError):
        TargetRef.parse("nonsense:x")


def test_selection_is_truncated() -> None:
    t = TargetRef("question", "Q-1", selection="я" * (SELECTION_MAX_CHARS + 50))
    assert t.selection is not None
    assert len(t.selection) == SELECTION_MAX_CHARS
    assert t.selection.endswith("…")
    assert lens_for(TargetRef("document", "d")).name == "document"
