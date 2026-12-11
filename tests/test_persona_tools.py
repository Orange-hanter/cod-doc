"""PER-005: MCP persona_* и роли истории в story_create / story_set_personas / story_get."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner
from mcp.server.fastmcp import FastMCP

from cod_doc.cli import main
from cod_doc.mcp.access_policy import READER_TOOLS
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
    _t("persona_create")(project=P, key="owner", title="Владелец", aliases=["хозяин"])
    _t("persona_create")(project=P, key="system", title="Система", kind="system")
    return P


def _story(story_id: str = "US-001", **kw: Any) -> dict[str, Any]:
    return _t("story_create")(  # type: ignore[no-any-return]
        project=P, story_id=story_id, narrative="n", priority="medium", **kw
    )


def _roles(story_id: str = "US-001") -> tuple[list[str], list[str]]:
    s = _t("story_get")(project=P, story_id=story_id)
    return [r["key"] for r in s["acted_by"]], [r["key"] for r in s["concerns"]]


def test_persona_crud_merge_delete(project: str) -> None:
    rows = _t("persona_list")(project=project)
    assert [(r["key"], r["story_count"]) for r in rows] == [("owner", 0), ("system", 0)]
    assert _t("persona_get")(project=project, key="owner")["aliases"] == ["хозяин"]
    assert _t("persona_get")(project=project, key="nobody") is None

    out = _t("persona_update")(project=project, key="owner", description="владеет агентством")
    assert out["description"] == "владеет агентством"

    _t("persona_create")(project=project, key="boss", title="Босс")
    _story(acted_by=["boss"])
    with pytest.raises(ValueError, match="merge"):
        _t("persona_delete")(project=project, key="boss")
    merged = _t("persona_merge")(project=project, src="boss", dst="owner")
    assert "Босс" in merged["aliases"]
    assert _roles() == (["owner"], [])
    assert _t("persona_get")(project=project, key="owner")["story_count"] == 1

    _t("persona_create")(project=project, key="temp", title="Временная")
    assert _t("persona_delete")(project=project, key="temp") == {"key": "temp", "deleted": True}
    with pytest.raises(ValueError, match="не найдена"):
        _t("persona_delete")(project=project, key="temp")


def test_story_create_with_roles_and_set_personas(project: str) -> None:
    out = _story(acted_by=["Система"], concerns=["хозяин"])
    assert out["persona"] == "Система"
    assert _roles() == (["system"], ["owner"])

    res = _t("story_set_personas")(project=project, story_id="US-001", acted_by=["owner"])
    assert res["changed"] is True
    assert _roles() == (["owner"], [])


def test_unknown_role_lists_suggestions_and_creates_nothing(project: str) -> None:
    with pytest.raises(ValueError, match="похожие: Владелец"):
        _story(acted_by=["Владелиц"])
    assert _t("story_get")(project=project, story_id="US-001") is None
    _story(acted_by=["owner"])
    with pytest.raises(ValueError, match="неизвестная роль"):
        _t("story_set_personas")(project=project, story_id="US-001", acted_by=["x"])


def test_story_create_requires_an_actor_from_the_catalog(project: str) -> None:
    """PER-015: свободного текста роли нет — ни параметра persona, ни истории без acted_by."""
    _story("US-001", acted_by=["хозяин"])
    assert _roles("US-001") == (["owner"], [])
    with pytest.raises(ValueError, match="acted_by"):
        _story("US-003")
    with pytest.raises(TypeError, match="persona"):
        _story("US-004", persona="Гость сайта")


def test_reader_sees_only_persona_reads() -> None:
    assert {"persona_list", "persona_get"} <= READER_TOOLS
    assert (
        not {"persona_create", "persona_update", "persona_merge", "persona_delete"} & READER_TOOLS
    )
    assert "story_set_personas" not in READER_TOOLS
