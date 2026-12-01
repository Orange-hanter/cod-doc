"""``cod-doc ask gaps`` на линзах раздела F (ASI-065, ASI-066): JSON разбирается."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from cod_doc.config import Config
from cod_doc.domain.entities import DocumentStatus, DocumentType
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import doc_service
from tests._ask_cli import ask

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.orm import Session


def _seed(fill: Callable[[Session, int], None]) -> None:
    entry = Config.load().get_project("demo")
    assert entry is not None
    factory, engine = db_for_entry(entry)
    with transactional(factory) as s:
        project = ProjectRepository(s).get_by_slug("demo")
        assert project is not None and project.row_id is not None
        fill(s, project.row_id)
    engine.dispose()


def _guide(s: Session, pid: int) -> None:
    doc = doc_service.create(
        s, project_id=pid, doc_key="guide", title="Guide", type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE, author="human:alice", owner="human:alice", reindex=False,
    )  # fmt: skip
    assert doc.row_id is not None
    doc_service.add_section(
        s, project_id=pid, document_id=doc.row_id, anchor="setup", heading="Setup", level=2,
        position=0, body="Коротко.", author="human:alice", reindex=False,
    )  # fmt: skip


def test_gaps_for_section(demo: None) -> None:
    _seed(_guide)
    res = ask("gaps", "section:guide#setup", "-p", "demo", "--json")
    assert res.exit_code == 0, res.output
    card = json.loads(res.stdout)
    assert card["target"] == {"kind": "section", "ref": "guide#setup"}
    assert card["lens"] == "section"
    assert {g["rule"] for g in card["gaps"]} == {"section.too_short", "section.no_outgoing_links"}
