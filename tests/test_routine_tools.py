"""WRK-014: MCP routine_create проверяет расписание."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cod_doc.cli import main
from cod_doc.mcp.server import mcp

if TYPE_CHECKING:
    from pathlib import Path


def _tool(name: str) -> Any:
    return mcp._tool_manager._tools[name].fn


def test_routine_create_rejects_unusable_cron(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    result = CliRunner().invoke(main, ["project", "add", str(root), "--name", "p"])
    assert result.exit_code == 0, result.output
    before = _tool("routine_list")(project="p")
    with pytest.raises(ValueError, match="minute hour day month weekday"):
        _tool("routine_create")(
            project="p", name="broken", check_name="doc_drift", cron="каждый день"
        )
    assert _tool("routine_list")(project="p") == before
    created = _tool("routine_create")(
        project="p", name="ok", check_name="doc_drift", cron="0 9 * * 1-5"
    )
    assert created["cron"] == "0 9 * * 1-5"
