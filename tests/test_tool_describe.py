"""Cycle-4: tool_describe(name) — middle layer between capabilities() and tools/list."""

from __future__ import annotations

from typing import Any

from cod_doc.mcp.server import mcp as live_mcp


def _get_tool(name: str) -> Any:
    return live_mcp._tool_manager._tools[name].fn


def test_describe_known_tool_returns_full_contract() -> None:
    describe = _get_tool("tool_describe")
    result = describe(name="task_create")
    assert result["found"] is True
    assert result["name"] == "task_create"
    assert result["family"] == "task"
    assert "input_schema" in result
    assert "project" in result["required_params"]
    assert isinstance(result["optional_params"], list)
    # COR-032: корень задачи — план, история или модуль; обязателен один, а не план.
    assert "title" in result["required_params"]
    optional = {p["name"] for p in result["optional_params"]}
    assert {"plan_scope", "section_letter", "story_id", "module"} <= optional
    assert result["deprecated"] is False


def test_describe_unknown_returns_hint() -> None:
    describe = _get_tool("tool_describe")
    result = describe(name="totally_made_up_tool")
    assert result["found"] is False
    assert "hint" in result
    assert "tool_search" in result["related_tools"]


def test_describe_includes_related_tools_from_same_family() -> None:
    describe = _get_tool("tool_describe")
    result = describe(name="task_create")
    related = result["related_tools"]
    assert any(r.startswith("task_") for r in related)
    # Must not include itself.
    assert "task_create" not in related


def test_describe_deprecated_tool_flagged() -> None:
    # STB-002 removed the legacy YAML CRUD tools; adr_deprecate's description
    # trips the DEPRECATED heuristic and stands in as the deprecated example.
    describe = _get_tool("tool_describe")
    result = describe(name="adr_deprecate")
    assert result["found"] is True
    assert result["deprecated"] is True


def test_describe_reports_the_type_of_enum_params() -> None:
    """Enum-параметр лежит в схеме за ``$ref``: без разбора ``task_list.status`` был бы ``["null"]``."""
    describe = _get_tool("tool_describe")
    broken = [
        f"{name}.{param['name']}: {param['type']}"
        for name in live_mcp._tool_manager._tools
        for param in describe(name=name)["optional_params"]
        if param["type"] in ([], ["null"], None)
        and param["name"] in {"status", "priority", "type", "kind", "depth", "scope", "trigger"}
    ]
    assert broken == []
    status = {p["name"]: p["type"] for p in describe(name="task_list")["optional_params"]}["status"]
    assert status == ["string", "null"]
