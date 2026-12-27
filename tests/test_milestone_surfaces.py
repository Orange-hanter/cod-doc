"""COR-040: MCP ``milestone_*`` и CLI ``milestone`` отдают одно и то же."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from mcp.server.fastmcp import FastMCP

from cod_doc.cli import main
from cod_doc.domain.entities import MilestoneHorizon
from cod_doc.mcp.access_policy import READER_TOOLS
from cod_doc.mcp.tools import milestone_tools
from tests.cli.test_story_sections_cli import PROJECT, _init_project

if TYPE_CHECKING:
    from pathlib import Path


def _t(name: str) -> Any:
    mcp = FastMCP("test")
    milestone_tools.register(mcp)
    return mcp._tool_manager._tools[name].fn


def test_mcp_and_cli_share_one_milestone(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    for args in (["create", "mp", "--principle", "x"], ["section", "create", "mp", "A", "Main"]):
        r = runner.invoke(main, ["plan", *args, "-p", PROJECT])
        assert r.exit_code == 0, r.output
    made = _t("milestone_create")(
        project=PROJECT,
        key="ctx",
        title="Контекст",
        horizon=MilestoneHorizon.NOW,
        required=["plan_section:mp#A"],
    )
    r = runner.invoke(main, ["milestone", "list", "-p", PROJECT, "--json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output) == [made] == _t("milestone_list")(project=PROJECT)

    update = ["milestone", "update", "ctx", "--horizon", "later", "-p", PROJECT, "--json"]
    r = runner.invoke(main, update)
    assert r.exit_code == 0, r.output
    assert json.loads(r.output) == {**made, "horizon": "later"}
    r = runner.invoke(main, [*update, "--clear-required"])
    assert json.loads(r.output)["items"] == []

    r = runner.invoke(main, ["milestone", "delete", "ctx", "-p", PROJECT])
    assert r.exit_code == 0, r.output
    with pytest.raises(ValueError, match="не найдена"):
        _t("milestone_delete")(project=PROJECT, key="ctx")


def test_cli_errors_are_one_line(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    base = ["milestone", "create", "-p", PROJECT, "--horizon", "now"]
    for args, needle in (
        (["Веха", "--title", "t"], "ключ вехи"),
        (["m", "--title", "t", "--required", "US-404"], "US-404"),
    ):
        r = runner.invoke(main, [*base, *args])
        assert r.exit_code != 0
        assert needle in r.output
        assert "Traceback" not in r.output


def test_reader_sees_milestones_but_does_not_write() -> None:
    assert "milestone_list" in READER_TOOLS
    assert READER_TOOLS.isdisjoint({"milestone_create", "milestone_update", "milestone_delete"})
