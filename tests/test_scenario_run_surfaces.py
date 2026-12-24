"""COR-046: CLI пишет от имени человека, MCP только читает."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cod_doc.cli import main
from cod_doc.mcp.access_policy import READER_TOOLS
from cod_doc.mcp.profiles import keep_tool
from cod_doc.mcp.server import mcp

if TYPE_CHECKING:
    from pathlib import Path

READ_TOOLS = {
    "story_verification_get",
    "story_verification_list",
    "story_verification_versions",
}
ME = ("--author", "human:dakh")


def _tool(name: str) -> Any:
    return mcp._tool_manager._tools[name].fn


def _cli(*args: str, ok: bool = True) -> str:
    r = CliRunner().invoke(main, [*args, "-p", "p"])
    assert (r.exit_code == 0) is ok, r.output
    return r.output


@pytest.fixture
def story(tmp_path: Path) -> None:
    root = tmp_path / "p"
    root.mkdir()
    r = CliRunner().invoke(main, ["project", "add", str(root), "--name", "p"])
    assert r.exit_code == 0, r.output
    _tool("persona_create")(project="p", key="owner", title="Владелец")
    _tool("story_create")(
        project="p", story_id="US-001", acted_by=["owner"], narrative="хочу видеть список",
        priority="high", acceptance=["список виден"], status="ready",
    )  # fmt: skip
    _tool("scenario_create")(
        project="p", title="Список", kind="happy_path", preconditions="есть данные",
        expected="список виден", steps=["открыть страницу"], group_key="g",
    )  # fmt: skip
    _tool("scenario_link")(
        project="p", scenario_id="SCN-001", to_kind="criterion", to_ref="US-001#0",
        relation="verifies",
    )  # fmt: skip


@pytest.mark.usefixtures("story")
def test_human_verifies_a_story_in_cli_and_mcp_reads_it() -> None:
    pending = _tool("story_verification_list")(project="p")
    assert (pending["total"], pending["stories"][0]["unchecked"]) == (1, 1)
    assert json.loads(_cli("scenario", "run", "pending", "--json")) == pending["stories"]

    _cli("scenario", "confirm", "SCN-001", *ME)
    _cli("scenario", "run", "start", "US-001", "--app-version", "1.0", *ME)
    mark = ("scenario", "run", "mark", "US-001", "SCN-001", *ME, "--verdict")
    assert "seen" in _cli(*mark, "failed", ok=False)
    _cli(*mark, "failed", "--seen", "пусто")
    assert _tool("scenario_get")(project="p", scenario_id="SCN-001")["last_result"]["seen"] == (
        "пусто"
    )
    _cli(*mark, "passed")
    assert "finished" in _cli("scenario", "run", "finish", "US-001", *ME)

    got = _tool("story_verification_get")(project="p", story_id="US-001")
    assert got["verified"] is True
    assert got["runs"][0]["results"][0]["verdict"] == "passed"
    assert json.loads(_cli("scenario", "run", "show", "US-001", "--json")) == got
    assert "SCN-001" in _cli("scenario", "run", "show", "US-001")
    assert _tool("story_verification_list")(project="p") == {"total": 0, "stories": []}


@pytest.mark.usefixtures("story")
def test_agent_cannot_confirm_anywhere() -> None:
    with pytest.raises(ValueError, match="scenario confirm SCN-001"):
        _tool("scenario_update")(
            project="p", scenario_id="SCN-001", status="confirmed", author="human:dakh"
        )
    for args in (
        ("scenario", "confirm", "SCN-001"),
        ("scenario", "update", "SCN-001", "--status", "confirmed"),
        ("scenario", "run", "start", "US-001", "--app-version", "1"),
    ):
        assert "human:<имя>" in _cli(*args, "--author", "agent:claude", ok=False).replace("\n", "")
    assert _tool("scenario_get")(project="p", scenario_id="SCN-001")["status"] == "draft"


@pytest.mark.usefixtures("story")
def test_cli_prints_square_brackets_as_text() -> None:
    """Название и увиденное — чужой текст: rich принял бы `[/p/x]` за закрывающий тег."""
    _tool("scenario_update")(project="p", scenario_id="SCN-001", title="GET [/p/x] list[int]")
    who = ("--author", "human:a[/b]")
    assert "human:a[/b]" in _cli("scenario", "confirm", "SCN-001", *who)
    _cli("scenario", "run", "start", "US-001", "--app-version", "1[/x]", *who)
    _cli(
        "scenario",
        "run",
        "mark",
        "US-001",
        "SCN-001",
        "--verdict",
        "failed",
        "--seen",
        "[/z]",
        *who,
    )
    shown = _cli("scenario", "run", "show", "US-001")
    assert "[/p/x]" in shown
    assert "[int]" in shown
    assert "[/z]" in shown


def test_mcp_has_no_way_to_write_a_run() -> None:
    names = {t.name for t in asyncio.run(mcp.list_tools())}
    assert {n for n in names if n.startswith("story_verification")} == READ_TOOLS
    assert not {n for n in names if n.startswith(("scenario_run", "scenario_confirm"))}
    assert READ_TOOLS <= READER_TOOLS
    for name in READ_TOOLS:
        assert keep_tool(name, "standard")
        assert not keep_tool(name, "minimal")


@pytest.mark.usefixtures("story")
def test_run_starts_on_the_newest_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    from cod_doc.services import release_tags

    start = ("scenario", "run", "start", "US-001", *ME)
    monkeypatch.setattr(release_tags, "version_tags", lambda _root, _url: [])
    assert "--app-version" in _cli(*start, ok=False)
    monkeypatch.setattr(release_tags, "version_tags", lambda _root, _url: ["v1.10.0", "v1.9.0"])
    assert _tool("story_verification_versions")(project="p") == ["v1.10.0", "v1.9.0"]
    assert json.loads(_cli("scenario", "run", "versions", "--json")) == ["v1.10.0", "v1.9.0"]
    assert "run on v1.10.0" in _cli(*start)


@pytest.mark.usefixtures("story")
def test_activity_list_mirrors_the_mcp_tool() -> None:
    """WRK-003: команду советует подпись под лентой «Активности»."""
    printed = _cli("activity", "list", "--kind", "scenario.created", "--limit", "5", "--json")
    assert json.loads(printed) == _tool("activity_list")(
        project="p", kind="scenario.created", limit=5
    )
    assert json.loads(printed)["total"] == 1
    assert "scenario.created" in _cli("activity", "list")
