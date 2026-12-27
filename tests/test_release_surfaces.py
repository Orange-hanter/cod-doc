"""COR-054: MCP ``release_*`` и CLI ``release`` отдают одно и то же."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from mcp.server.fastmcp import FastMCP

from cod_doc.cli import main
from cod_doc.mcp.access_policy import READER_TOOLS
from cod_doc.mcp.tools import release_tools
from tests.cli.test_story_sections_cli import PROJECT, _init_project

if TYPE_CHECKING:
    from pathlib import Path


def _t(name: str) -> Any:
    mcp = FastMCP("test")
    release_tools.register(mcp)
    return mcp._tool_manager._tools[name].fn


def test_mcp_and_cli_share_one_record(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    at = "2026-12-20T09:30:00+00:00"
    made = _t("release_record")(project=PROJECT, version="v1.0.0", released_at=at, summary="Первый")
    r = runner.invoke(main, ["release", "list", "-p", PROJECT, "--json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output) == [made] == _t("release_list")(project=PROJECT)

    r = runner.invoke(
        main, ["release", "record", "v1.0.0", "--at", at, "--summary", "", "-p", PROJECT, "--json"]
    )
    assert r.exit_code == 0, r.output
    assert json.loads(r.output) == {**made, "summary": None}

    r = runner.invoke(main, ["release", "delete", "v1.0.0", "-p", PROJECT])
    assert r.exit_code == 0, r.output
    with pytest.raises(ValueError, match="не найден"):
        _t("release_delete")(project=PROJECT, version="v1.0.0")


def test_cli_errors_are_one_line(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    for at, needle in (("вчера", "--at"), ("2999-01-01", "в будущем")):
        r = runner.invoke(main, ["release", "record", "v1", "--at", at, "-p", PROJECT])
        assert r.exit_code != 0
        assert needle in r.output
        assert "Traceback" not in r.output


def test_reader_sees_releases_but_does_not_write() -> None:
    assert "release_list" in READER_TOOLS
    assert READER_TOOLS.isdisjoint({"release_record", "release_delete"})
