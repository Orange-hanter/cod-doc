"""COR-033: одни правила и один текст отказа на MCP и CLI; докстринги и справка — по машине."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from cod_doc.cli import main
from cod_doc.mcp.server import mcp
from cod_doc.services.story_status_machine import ALLOWED_TRANSITIONS
from tests.test_relation_tools import project  # noqa: F401 — фикстура проекта

REPO = Path(__file__).resolve().parents[1]
SID = "US-007"


def _status(to: str, **kw: Any) -> str:
    out = mcp._tool_manager._tools["story_update_status"].fn(
        project="p", story_id=SID, new_status=to, **kw
    )
    return str(out["status"])


def _cli(*args: str) -> tuple[int, str]:
    r = CliRunner().invoke(main, [*args, "-p", "p"], terminal_width=1000, env={"COLUMNS": "1000"})
    return r.exit_code, r.output


def test_mcp_and_cli_walk_the_same_path(project: str) -> None:  # noqa: F811
    assert _cli("story", "status", SID, "ready")[0] == 0
    assert _status("in_progress") == "in_progress"
    assert _cli("story", "status", SID, "in_review")[0] == 0

    code, out = _cli("story", "status", SID, "accepted")  # автор по умолчанию — cli
    assert code == 1
    assert "--author human:<имя>" in out

    for attempt in (lambda: _status("draft"), lambda: _status("in_progress")):
        with pytest.raises(ValueError, match=r"in_review"):
            attempt()
    code, out = _cli("story", "status", SID, "in_progress")
    assert code == 1
    assert "reason" in out
    assert _cli("story", "status", SID, "accepted", "--author", "human:dakh")[0] == 0
    assert _status("in_progress", reason="не то") == "in_progress"


@pytest.mark.parametrize("author", ["mcp", "human:x", "human:web"])
@pytest.mark.parametrize("via", ["direct", "tool_call_safe"])
def test_mcp_never_accepts(project: str, author: str, via: str) -> None:  # noqa: F811
    """Автора в MCP называет сама модель, поэтому имя человека там ничего не доказывает."""
    for to in ("ready", "in_progress", "in_review"):
        _status(to)
    args = {"project": "p", "story_id": SID, "new_status": "accepted", "author": author}
    tools = mcp._tool_manager._tools
    if via == "direct":
        with pytest.raises(ValueError) as exc:
            tools["story_update_status"].fn(**args)
        text = str(exc.value)
    else:
        out = asyncio.run(tools["tool_call_safe"].fn("story_update_status", args))
        assert out["ok"] is False
        text = out["error"]["message"]
    assert f"/p/p/stories/{SID}" in text
    assert f"cod-doc story status {SID} accepted -p p --author human:<имя>" in text
    assert "`ready`" in text
    assert tools["story_get"].fn(project="p", story_id=SID)["status"] == "in_review"


def test_create_refuses_results_of_work(project: str) -> None:  # noqa: F811
    tool = mcp._tool_manager._tools["story_create"].fn
    with pytest.raises(ValueError, match=r"нельзя создать.*`ready`"):
        tool(project="p", story_id="US-900", narrative="n", priority="low", status="accepted")
    code, out = _cli(
        "story", "create", "--id", "US-900", "--narrative", "n", "--priority", "low",
        "--status", "accepted",
    )  # fmt: skip
    assert code == 2
    assert "'draft', 'ready', 'deferred'" in out


@pytest.mark.parametrize("surface", ["mcp", "cli", "doc"])
def test_descriptions_match_the_machine(surface: str) -> None:
    if surface == "mcp":
        text = mcp._tool_manager._tools["story_update_status"].description
    elif surface == "cli":
        text = CliRunner().invoke(main, ["story", "status", "--help"]).output
    else:
        doc = REPO / "docs/system/capabilities/user-stories-graph.md"
        text = doc.read_text(encoding="utf-8").replace("`", "").replace(" (с причиной)", "")
    lines = [" ".join(line.replace("(--reason)", "").split()) for line in text.splitlines()]
    for current, targets in ALLOWED_TRANSITIONS.items():
        tail = ", ".join(targets)
        if surface == "doc":
            assert any(x.startswith(f"| {current} |") and x.endswith(f"| {tail} |") for x in lines)
        else:
            assert f"{current} → {tail}" in lines
