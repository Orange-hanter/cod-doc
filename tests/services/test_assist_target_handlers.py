"""ASI-027: сессии следуют за предметом — перенос по событиям документа, удаление по EntityDeleted."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select, text

import tests.services.test_assist_turn_start as base
from cod_doc.config import Config
from cod_doc.domain.entities import AssistSessionStatus
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import transactional
from cod_doc.infra.models import (
    AssistMessageModel,
    AssistSessionModel,
    AssistTurnModel,
    LlmSpendModel,
)
from cod_doc.services import doc_service as docs
from cod_doc.services import question_service, search_service
from cod_doc.services.assist_service import AssistTargetError, store, turn_run
from tests._json import as_json
from tests._scripted_adapter import ScriptedAdapter
from tests.services.test_assist_turn_start import NOW, _cfg
from tests.services.test_doc_rename_section import _doc

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

factory, pid, s = base.factory, base.pid, base.s
AUTHOR = "human:alice"


def _chip(ref: str, source: str = "attached") -> dict[str, Any]:
    return {"ref": ref, "source": source, "by": AUTHOR, "excluded": False}


def _make(
    s: Session, pid: ProjectId, kind: str, ref: str, *, context: list[dict[str, Any]] | None = None
) -> AssistSessionModel:
    return store.create_session(
        s, pid, kind=kind, ref=ref, uid=None, lens=kind, author=AUTHOR, title=ref,
        context=as_json(context or []), now=NOW,
    )  # fmt: skip


def _refs(s: Session) -> dict[str, str]:
    return {
        r.session_id: r.target_ref
        for r in s.scalars(select(AssistSessionModel).order_by(AssistSessionModel.row_id))
    }


def _docs(s: Session, pid: ProjectId) -> tuple[int, int]:
    return _doc(s, pid, "x/old", [("intro", "a"), ("data-model", "b")]), _doc(
        s, pid, "x/other", [("intro", "c")]
    )


def test_document_rename_moves_session_target(s: Session, pid: ProjectId) -> None:
    old_id, _ = _docs(s, pid)
    _make(s, pid, "document", "x/old", context=[_chip("document:x/old", "target")])
    _make(s, pid, "section", "x/old#intro", context=[_chip("section:x/old#intro", "target")])
    _make(s, pid, "section", "x/other#intro")
    keep = _make(s, pid, "document", "x/other", context=[_chip("adr:ADR-001")])
    docs.rename(s, project_id=pid, document_id=old_id, new_doc_key="x/new", author=AUTHOR)
    assert _refs(s) == {
        "AS-001": "x/new", "AS-002": "x/new#intro", "AS-003": "x/other#intro", "AS-004": "x/other",
    }  # fmt: skip
    assert [c["ref"] for c in s.get(AssistSessionModel, 1).context_json] == ["document:x/new"]  # type: ignore[union-attr]
    assert [c["ref"] for c in s.get(AssistSessionModel, 2).context_json] == ["section:x/new#intro"]  # type: ignore[union-attr]
    assert keep.context_json == [_chip("adr:ADR-001")]


def test_section_anchor_change_moves_section_sessions(s: Session, pid: ProjectId) -> None:
    old_id, _ = _docs(s, pid)
    _make(s, pid, "section", "x/old#data-model", context=[_chip("section:x/old#data-model")])
    _make(s, pid, "section", "x/old#intro")
    _make(s, pid, "section", "x/other#data-model")
    docs.rename_section(
        s,
        project_id=pid,
        document_id=old_id,
        anchor="data-model",
        heading="Model v2",
        author=AUTHOR,
    )
    assert _refs(s) == {
        "AS-001": "x/old#model-v2", "AS-002": "x/old#intro", "AS-003": "x/other#data-model",
    }  # fmt: skip
    assert s.get(AssistSessionModel, 1).context_json[0]["ref"] == "section:x/old#model-v2"  # type: ignore[union-attr]


def test_rename_collision_keeps_newer_open_session(s: Session, pid: ProjectId) -> None:
    old_id, _ = _docs(s, pid)
    moving = _make(s, pid, "document", "x/old")
    newer = _make(s, pid, "document", "x/new")
    docs.rename(s, project_id=pid, document_id=old_id, new_doc_key="x/new", author=AUTHOR)
    assert (moving.status, moving.target_ref, newer.status) == ("closed", "x/new", "open")
    assert moving.summary and "Ходов: 0" in moving.summary


@pytest.mark.parametrize(("ceiling", "indexed"), [("off", 0), ("draft", 1)])
def test_rename_collision_close_respects_node_ceiling(
    s: Session, pid: ProjectId, ceiling: str, indexed: int
) -> None:
    """ASI-026: закрытие обработчиком события видит потолок узла — итог при ``off`` не в индексе."""
    node = Config()
    node.assist.max_access_level = ceiling  # type: ignore[assignment]
    node.save()
    old_id, _ = _docs(s, pid)
    _make(s, pid, "document", "x/old")
    _make(s, pid, "document", "x/new")
    docs.rename(s, project_id=pid, document_id=old_id, new_doc_key="x/new", author=AUTHOR)
    rows = s.execute(text("SELECT count(*) FROM db_search_idx WHERE kind = 'assist'")).scalar()
    assert rows == indexed


def test_entity_delete_removes_sessions(s: Session, pid: ProjectId) -> None:
    closed = _make(s, pid, "question", "Q-001")
    closed.status, closed.summary = AssistSessionStatus.CLOSED, "итог про вопрос"
    s.flush()
    search_service.index_assist_session(s, closed)
    base._start(s, pid)  # Q-001: открытая сессия, ход, реплика
    other = _make(s, pid, "question", "Q-002")
    question_service.delete(s, project_id=pid, question_id="Q-001", author=AUTHOR)
    assert _refs(s) == {other.session_id: "Q-002"}
    for model in (AssistTurnModel, AssistMessageModel):
        assert s.scalar(select(func.count()).select_from(model)) == 0
    assert s.execute(text("SELECT count(*) FROM db_search_idx WHERE kind = 'assist'")).scalar() == 0


def test_document_delete_removes_section_sessions(s: Session, pid: ProjectId) -> None:
    _docs(s, pid)
    _make(s, pid, "document", "x/old")
    _make(s, pid, "section", "x/old#intro")
    _make(s, pid, "section", "x/other#intro")
    docs.delete(s, project_id=pid, doc_key="x/old", author=AUTHOR)
    assert list(_refs(s).values()) == ["x/other#intro"]


async def test_delete_with_active_turn(factory: sessionmaker[Session], pid: ProjectId) -> None:
    with transactional(factory) as s:
        ticket = base._start(s, pid)
    with transactional(factory) as s:
        question_service.delete(s, project_id=pid, question_id="Q-001", author=AUTHOR)
    adapter = ScriptedAdapter([])
    with pytest.raises(AssistTargetError):
        await turn_run(factory, pid, ticket.turn_id, adapter=adapter, cfg=_cfg())
    assert adapter.calls == []
    with transactional(factory) as s:
        assert s.scalar(select(func.count()).select_from(AssistMessageModel)) == 0
        assert s.scalar(select(func.count()).select_from(LlmSpendModel)) == 0
