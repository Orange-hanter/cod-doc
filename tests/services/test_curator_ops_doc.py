"""ASI-033 (RFC 37 §14.3, §22.2): операции section_patch и section_add."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.services import approval_service, doc_service
from cod_doc.services.curator_ops import CURATOR_OPS, ApplyContext, CuratorOpError
from tests._json import as_json
from tests.services.test_curator_ops_contract import (
    _BODY,
    CONTRACT_CASES,
    _add_section,
    _doc,
    _patch,
    _project,
    _propose,
)

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

_ADD: dict[str, Any] = {"doc_key": "guide", "heading": "Новая секция", "body": "Текст.\n"}


def _approve(session: Session, pid: ProjectId, approval_id: str) -> dict[str, Any]:
    return as_json(
        approval_service.resolve(
            session, pid, approval_id, decision="approve", resolved_by="human:dakh"
        )
    )


def _ranks(session: Session, pid: ProjectId, doc_id: int) -> dict[str, str | None]:
    return {s.anchor: s.rank for s in doc_service.get_sections(session, doc_id, project_id=pid)}


def test_section_add_goes_stale_when_toc_changes(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        doc_id = _doc(session, pid)
        approval_id = _propose(session, pid, CONTRACT_CASES["section_add"], dict(_ADD))
        _add_section(session, pid, "other")

        result = _approve(session, pid, approval_id)

        assert result["approval"]["status"] == "expired"
        assert "новая-секция" not in _ranks(session, pid, doc_id)


def test_section_add_survives_body_edit_of_other_section(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        doc_id = _doc(session, pid)
        approval_id = _propose(session, pid, CONTRACT_CASES["section_add"], dict(_ADD))
        _patch(session, pid, "usage", _BODY + "Правка человека.\n")

        result = _approve(session, pid, approval_id)

        assert result["approval"]["status"] == "approved"
        assert "новая-секция" in _ranks(session, pid, doc_id)


def test_section_add_lands_right_after_the_anchor_and_reranks_nobody(
    engine_with_schema: Engine,
) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        doc_id = _doc(session, pid)
        before = _ranks(session, pid, doc_id)
        args = {**_ADD, "anchor": "between", "after_anchor": "setup"}
        approval_id = _propose(session, pid, CONTRACT_CASES["section_add"], args)

        result = _approve(session, pid, approval_id)

        after = _ranks(session, pid, doc_id)
        assert list(after) == ["setup", "between", "usage"]
        assert {a: r for a, r in after.items() if a != "between"} == before
        assert result["applied"]["anchor"] == "between"


def test_section_add_rejects_taken_anchor(engine_with_schema: Engine) -> None:
    op = CURATOR_OPS["section_add"]
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        doc_id = _doc(session, pid)
        before = _ranks(session, pid, doc_id)

        for args in ({**_ADD, "anchor": "setup"}, {**_ADD, "heading": "Setup"}):
            with pytest.raises(CuratorOpError):
                op.preview(session, pid, args)
            with pytest.raises(CuratorOpError):
                op.apply(session, pid, args, "human:dakh", ApplyContext())

        assert _ranks(session, pid, doc_id) == before


@pytest.mark.parametrize(
    "extra",
    [{"heading": " "}, {"body": ""}, {"level": 7}, {"level": "2"}, {"after_anchor": "нет"}],
)
def test_section_add_rejects_bad_args(engine_with_schema: Engine, extra: dict[str, Any]) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        _doc(session, pid)

        with pytest.raises(CuratorOpError):
            CURATOR_OPS["section_add"].preview(session, pid, {**_ADD, **extra})


def test_section_patch_rejects_noop(engine_with_schema: Engine) -> None:
    op = CURATOR_OPS["section_patch"]
    args = {"doc_key": "guide", "anchor": "setup", "new_body": _BODY}
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        _doc(session, pid)
        head = op.head(session, pid, args)

        with pytest.raises(CuratorOpError, match="нет изменений"):
            op.preview(session, pid, args)
        with pytest.raises(CuratorOpError, match="нет изменений"):
            op.apply(session, pid, args, "human:dakh", ApplyContext())

        assert op.head(session, pid, args) == head


def test_section_patch_comment_ids_are_validated_and_stay_out_of_the_fingerprint(
    engine_with_schema: Engine,
) -> None:
    args: dict[str, Any] = {"doc_key": "guide", "anchor": "setup", "new_body": "Новое.\n"}
    assert approval_service.doc_patch_fingerprint(
        "section_patch", {**args, "comment_ids": [3, 1]}
    ) == approval_service.doc_patch_fingerprint("section_patch", args)
    assert approval_service.doc_patch_fingerprint(
        "section_patch", {**args, "new_body": "Другое.\n"}
    ) != approval_service.doc_patch_fingerprint("section_patch", args)

    op = CURATOR_OPS["section_patch"]
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        _doc(session, pid)

        assert op.preview(session, pid, {**args, "comment_ids": [3, 1]})
        with pytest.raises(CuratorOpError, match="comment_ids"):
            op.preview(session, pid, {**args, "comment_ids": "3,1"})


def test_section_patch_rejects_args_outside_allowlist(engine_with_schema: Engine) -> None:
    op = CURATOR_OPS["section_patch"]
    args = {"doc_key": "guide", "anchor": "setup", "new_body": "Новое.\n", "heading": "Чужое"}
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        _doc(session, pid)

        with pytest.raises(CuratorOpError, match="вне допустимого набора"):
            op.preview(session, pid, args)
        with pytest.raises(CuratorOpError, match="вне допустимого набора"):
            op.apply(session, pid, args, "human:dakh", ApplyContext())
