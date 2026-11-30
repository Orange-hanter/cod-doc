"""ASI-039: MCP ``approval_resolve`` — правленые аргументы и одно событие решения."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mcp.server.fastmcp import FastMCP
from sqlalchemy import select

from cod_doc.infra.db import transactional
from cod_doc.infra.models import ActivityEventModel
from cod_doc.mcp.tools import approval_tools
from tests.cli.test_approval_cli import (  # noqa: F401
    _PROJECT,
    _propose,
    _setup_body,
    factory,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.orm import sessionmaker


def _tool(name: str) -> Callable[..., Any]:
    mcp = FastMCP("test")
    approval_tools.register(mcp)
    fn: Callable[..., Any] = mcp._tool_manager._tools[name].fn
    return fn


def test_approval_resolve_edited_args(factory: sessionmaker) -> None:  # noqa: F811
    approval_id = _propose(factory)
    edited = {"doc_key": "guide", "anchor": "setup", "old": "old.md", "new": "edited.md"}

    result = _tool("approval_resolve")(
        project=_PROJECT,
        approval_id=approval_id,
        decision="approve",
        resolved_by="human:dakh",
        edited_args=edited,
    )

    assert result["approval"]["status"] == "approved"
    assert result["approval"]["payload"]["applied_args"] == edited
    assert "[гайд](edited.md)" in _setup_body(factory)


def test_approval_resolve_emits_single_event(factory: sessionmaker) -> None:  # noqa: F811
    approval_id = _propose(factory)

    _tool("approval_resolve")(
        project=_PROJECT, approval_id=approval_id, decision="deny", resolved_by="human:dakh"
    )

    with transactional(factory, commit=False) as session:
        events = session.scalars(
            select(ActivityEventModel).where(
                ActivityEventModel.kind == "approval.resolved",
                ActivityEventModel.scope_id == approval_id,
            )
        ).all()
    assert len(events) == 1


def _events(factory: sessionmaker, kind: str, approval_id: str) -> int:  # noqa: F811
    with transactional(factory, commit=False) as session:
        return len(
            session.scalars(
                select(ActivityEventModel).where(
                    ActivityEventModel.kind == kind, ActivityEventModel.scope_id == approval_id
                )
            ).all()
        )


def test_approval_request_emits_single_event(factory: sessionmaker) -> None:  # noqa: F811
    out = _tool("approval_request")(
        project=_PROJECT, approval_type="manual", requested_by="human:dakh"
    )

    assert _events(factory, "approval.requested", out["approval_id"]) == 1


def test_approval_cancel_emits_single_event(factory: sessionmaker) -> None:  # noqa: F811
    approval_id = _propose(factory)

    _tool("approval_cancel")(
        project=_PROJECT, approval_id=approval_id, reason="не нужно", cancelled_by="human:dakh"
    )

    assert _events(factory, "approval.cancelled", approval_id) == 1
