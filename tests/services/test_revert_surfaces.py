"""DEBT-077: ``revision_revert`` и ``cod-doc revision revert`` называют новую ревизию.

Раньше обе поверхности отдавали id и автора той ревизии, которую откатывали.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner
from mcp.server.fastmcp import FastMCP

from cod_doc.cli import main
from cod_doc.config import Config
from cod_doc.domain.entities import DocumentStatus, DocumentType, EntityKind
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.mcp.tools import revision_tools
from cod_doc.services import doc_service, revision_service
from cod_doc.services.project_lookup import require_project_id
from tests._json import as_json

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.orm import Session, sessionmaker

_SLUG = "undo"


@pytest.fixture
def factory(tmp_path: Path, isolated_cod_doc_home: Path) -> Iterator[sessionmaker[Session]]:
    root = tmp_path / _SLUG
    root.mkdir()
    result = CliRunner().invoke(main, ["project", "add", str(root), "--name", _SLUG])
    assert result.exit_code == 0, result.output
    entry = Config.load().get_project(_SLUG)
    assert entry is not None
    sessions, engine = db_for_entry(entry)
    try:
        yield sessions
    finally:
        engine.dispose()


async def test_both_surfaces_return_the_inverse_revision(factory: sessionmaker[Session]) -> None:
    with transactional(factory) as session:
        pid = require_project_id(session, _SLUG)
        doc = doc_service.create(
            session,
            project_id=pid,
            doc_key="d",
            type=DocumentType.GUIDE,
            status=DocumentStatus.DRAFT,
            title="D",
            author="human:test",
        )
        assert doc.row_id is not None
        section = doc_service.add_section(
            session,
            project_id=pid,
            document_id=doc.row_id,
            anchor="s",
            heading="S",
            level=2,
            position=0,
            body="до",
            author="human:test",
        )
        doc_id, section_id = doc.row_id, section.row_id
        assert section_id is not None

    def edit_and_head(body: str | None) -> str:
        with transactional(factory) as session:
            if body is not None:
                doc_service.patch_section(
                    session,
                    project_id=pid,
                    document_id=doc_id,
                    anchor="s",
                    new_body=body,
                    author="human:test",
                )
            head = revision_service.head_for_entity(
                session, EntityKind.SECTION, section_id, project_id=pid
            )
        assert head is not None
        return head

    mcp = FastMCP("test")
    revision_tools.register(mcp)
    edited = edit_and_head("после")
    _, answer = as_json(
        await mcp.call_tool(
            "revision_revert", {"project": _SLUG, "revision_id": edited, "author": "agent:undo"}
        )
    )
    assert answer == {
        "reverted": edited,
        "new_revision_id": edit_and_head(None),
        "author": "agent:undo",
    }
    assert answer["new_revision_id"] != edited

    edited = edit_and_head("ещё раз")
    result = CliRunner().invoke(main, ["revision", "revert", edited, "-p", _SLUG])
    assert result.exit_code == 0, result.output
    head = edit_and_head(None)
    assert head != edited
    assert f"New revision: {head}" in result.output
