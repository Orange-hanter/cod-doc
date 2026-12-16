"""COR-032: три корня задачи на MCP, CLI и REST — одни правила и один текст отказа."""

from __future__ import annotations

import json
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

from cod_doc.cli import main
from cod_doc.mcp.server import mcp
from tests.test_relation_tools import project  # noqa: F401 — фикстура проекта


def _t(name: str) -> Any:
    return mcp._tool_manager._tools[name].fn


def _cli(*args: str) -> tuple[int, str]:
    result = CliRunner().invoke(main, [*args, "-p", "p"], terminal_width=1000)
    return result.exit_code, result.output


def _create_cli(*root: str) -> tuple[int, str]:
    return _cli(
        "task", "create", "--title", "t", "--type", "chore", "--priority", "low", *root
    )  # fmt: skip


def _create_mcp(**root: Any) -> dict[str, Any]:
    return _t("task_create")(project="p", title="m", type="chore", priority="low", **root)


def _rest(**root: Any) -> Any:
    from cod_doc.api.server import app

    with TestClient(app) as client:
        return client.post("/api/projects/p/tasks", json={"title": "r", **root})


@pytest.fixture
def modules(project: str) -> None:  # noqa: F811
    for key in ("stock", "supply"):
        _t("story_section_create")(project=project, key=key, title=key.title())
    _t("story_set_section")(project=project, story_id="US-007", key="stock")


@pytest.mark.parametrize(
    "root",
    [
        {},
        {"plan_scope": "x"},
        {"section_letter": "A"},
        {"plan_scope": "x", "section_letter": "A", "module": "stock"},
        {"story_id": "US-064"},
        {"story_id": "US-007", "module": "supply"},
        {"story_id": "US-404"},
        {"module": "nope"},
    ],
)
def test_refusals_share_one_text(modules: None, root: dict[str, str]) -> None:
    with pytest.raises(ValueError) as exc:
        _create_mcp(**root)
    text = str(exc.value)
    flags = {
        "plan_scope": "--plan",
        "section_letter": "--section",
        "story_id": "--story",
        "module": "--module",
    }
    code, out = _create_cli(*(x for k, v in root.items() for x in (flags[k], v)))
    assert code != 0
    assert text in out
    if root and set(root) <= {"story_id", "module"}:
        response = _rest(**root)
        assert (response.status_code, response.json()["detail"]) == (422, text)
    assert _t("task_list")(project="p")["total"] == 0
    assert _t("plan_list")(project="p") == []


def test_every_surface_creates_under_story_and_module(modules: None) -> None:
    by_story = _create_mcp(story_id="US-007")
    assert (by_story["task_id"], by_story["plan_scope"]) == ("WRK-001", "stream")
    assert (by_story["module_key"], by_story["story_id"]) == ("stock", "US-007")
    assert _create_cli("--story", "US-007")[0] == 0
    assert _create_cli("--module", "stock")[0] == 0
    created = _rest(module="stock").json()
    assert (created["id"], created["story_id"]) == ("WRK-004", None)
    assert _rest(story_id="US-007").json()["story_id"] == "US-007"

    listed = _t("task_list")(project="p", module="stock")
    assert listed["total"] == 5
    assert {row["module_key"] for row in listed["items"]} == {"stock"}
    assert _t("task_list")(project="p", module="supply")["total"] == 0
    rows = json.loads(_cli("task", "list", "--module", "stock", "--json")[1])
    assert [r["task_id"] for r in rows] == [f"WRK-00{i}" for i in range(1, 6)]
    code, out = _cli("task", "list", "--module", "nope")
    assert code != 0
    assert "module 'nope' not found" in out

    shown = json.loads(_cli("story", "section", "show", "stock", "--json")[1])
    assert shown["support_tasks"] == [
        {"task_id": "WRK-003", "status": "todo", "title": "t"},
        {"task_id": "WRK-004", "status": "todo", "title": "r"},
    ]
    assert "support task: WRK-003 [todo] t" in _cli("story", "section", "show", "stock")[1]


def test_dry_run_leaves_no_stream_plan(modules: None) -> None:
    assert _create_mcp(module="stock", dry_run=True)["task_id"] == "WRK-001"
    assert _t("plan_list")(project="p") == []


def test_rest_without_root_keeps_the_legacy_plan(modules: None) -> None:
    assert _rest().json()["id"] == "LEG-001"


def test_create_many_refuses_a_module_in_an_item(modules: None) -> None:
    _t("plan_create")(
        project="p", scope="pl", principle="x", sections=[{"letter": "A", "title": "A"}]
    )
    got = _t("task_create_many")(
        project="p",
        plan_scope="pl",
        section_letter="A",
        items=[{"title": "a", "story_id": "US-007"}, {"title": "b", "module": "stock"}],
        continue_on_error=True,
    )
    assert [t["story_id"] for t in got["created"]] == ["US-007"]
    assert [(e["index"], e["code"]) for e in got["errors"]] == [(1, "validation")]
    assert "not both" in got["errors"][0]["message"]
