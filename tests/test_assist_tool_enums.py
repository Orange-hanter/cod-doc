"""Закрытые словари параметров assist-тулов видны клиенту: ``enum`` = членам domain."""

from __future__ import annotations

from mcp.server.fastmcp import FastMCP

from cod_doc.domain.entities import (
    AssistAccessLevel,
    AssistMode,
    AssistSessionStatus,
    AssistTargetKind,
)
from cod_doc.mcp.tools import assist_tools

_PARAMS = (
    ("assist_gaps", "target_kind", AssistTargetKind),
    ("assist_open", "target_kind", AssistTargetKind),
    ("assist_list", "status", AssistSessionStatus),
    ("assist_turn", "mode", AssistMode),
    ("assist_policy_set", "access_level", AssistAccessLevel),
)


async def test_tool_schema_enums_match_domain() -> None:
    mcp = FastMCP("t")
    assist_tools.register(mcp)
    tools = {t.name: t.inputSchema for t in await mcp.list_tools()}
    for tool, param, enum in _PARAMS:
        defs = tools[tool].get("$defs", {})
        assert defs[enum.__name__]["enum"] == [m.value for m in enum], (tool, param)
        assert enum.__name__ in str(tools[tool]["properties"][param]), (tool, param)
