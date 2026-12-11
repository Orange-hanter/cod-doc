"""PER-013: story_list(persona=) на MCP и CLI — роль исполнитель или адресат."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner
from mcp.server.fastmcp import FastMCP

from cod_doc.cli import main
from cod_doc.mcp.tools import persona_tools, story_tools

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

P = "p"


def _t(name: str) -> Callable[..., Any]:
    mcp = FastMCP("test")
    story_tools.register(mcp)
    persona_tools.register(mcp)
    return mcp._tool_manager._tools[name].fn  # type: ignore[no-any-return]


@pytest.fixture
def project(tmp_path: Path, isolated_cod_doc_home: Path) -> str:
    root = tmp_path / P
    root.mkdir()
    assert CliRunner().invoke(main, ["project", "add", str(root), "--name", P]).exit_code == 0
    _t("persona_create")(project=P, key="venue-manager", title="Управляющий")
    _t("persona_create")(project=P, key="staff", title="Сотрудник", aliases=["персонал"])
    create = _t("story_create")
    create(project=P, story_id="US-060", narrative="n", priority="medium",
           acted_by=["venue-manager"], concerns=["staff"])  # fmt: skip
    create(project=P, story_id="US-061", narrative="n", priority="medium", acted_by=["staff"])
    _t("persona_create")(project=P, key="guest", title="Гость")
    create(project=P, story_id="US-062", narrative="n", priority="medium", acted_by=["guest"])
    return P


def test_mcp_story_list_persona_matches_addressee(project: str) -> None:
    rows = _t("story_list")(project=project, persona="staff")
    assert [r["story_id"] for r in rows] == ["US-060", "US-061"]
    us060 = rows[0]
    assert us060["persona"] == "Управляющий"
    assert [p["key"] for p in us060["acted_by"]] == ["venue-manager"]
    assert [p["key"] for p in us060["concerns"]] == ["staff"]


def test_mcp_story_list_by_alias_and_title(project: str) -> None:
    assert [r["story_id"] for r in _t("story_list")(project=project, persona="персонал")] == [
        "US-060",
        "US-061",
    ]
    assert [r["story_id"] for r in _t("story_list")(project=project, persona="Управляющий")] == [
        "US-060"
    ]


def test_mcp_story_list_without_filter_lists_every_story(project: str) -> None:
    rows = {r["story_id"]: r for r in _t("story_list")(project=project)}
    assert set(rows) == {"US-060", "US-061", "US-062"}
    assert rows["US-062"]["persona"] == "Гость"
    assert [p["key"] for p in rows["US-062"]["acted_by"]] == ["guest"]


def test_mcp_story_list_unknown_persona_suggests(project: str) -> None:
    with pytest.raises(ValueError, match="похожие: Сотрудник"):
        _t("story_list")(project=project, persona="Сотрудниг")


def test_cli_story_list_persona(project: str) -> None:
    res = CliRunner().invoke(main, ["story", "list", "-p", project, "--persona", "staff", "--json"])
    assert res.exit_code == 0, res.output
    rows = json.loads(res.output)
    assert [r["story_id"] for r in rows] == ["US-060", "US-061"]
    assert [p["key"] for p in rows[0]["concerns"]] == ["staff"]
    assert rows[0]["persona"] == "Управляющий"


def test_cli_story_list_unknown_persona(project: str) -> None:
    res = CliRunner(env={"FORCE_COLOR": None}).invoke(
        main, ["story", "list", "-p", project, "--persona", "Сотрудниг"]
    )
    assert res.exit_code == 1
    assert "похожие: Сотрудник" in res.output
