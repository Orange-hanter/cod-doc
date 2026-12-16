"""COR-033: очередь работ на MCP, CLI и странице дорожной карты — одна и та же."""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP

from cod_doc.cli import main
from cod_doc.config import Config
from cod_doc.domain.entities import Priority, TaskType, UserStoryStatus
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.mcp.access_policy import READER_TOOLS
from cod_doc.mcp.profiles import keep_tool
from cod_doc.services import plan_service, story_service, task_service
from cod_doc.services.project_lookup import require_project_id
from tests._roles import role

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

SLUG = "queueproj"
EXTRA = 30  # хвост, который страница сворачивает
HEAD = ["plan:rfc", "story:US-001", "story:US-002"]


def _cli(*args: str, ok: bool = True) -> str:
    result = CliRunner().invoke(main, [*args, "-p", SLUG], env={"FORCE_COLOR": ""})
    assert (result.exit_code == 0) is ok, result.output
    assert "Traceback" not in result.output
    return result.output


def _tool(name: str, **kwargs: Any) -> dict[str, Any]:
    from cod_doc.mcp.tools import queue_tools

    mcp = FastMCP("test")
    queue_tools.register(mcp)
    out = mcp._tool_manager._tools[name].fn(project=SLUG, **kwargs)
    json.dumps(out)
    assert isinstance(out, dict)
    return out


def _refs(items: list[dict[str, Any]]) -> list[str]:
    return [f"{i['kind']}:{i['ref']}" for i in items]


@pytest.fixture
def client(tmp_path: Path) -> Iterator[TestClient]:
    root = tmp_path / SLUG
    root.mkdir()
    result = CliRunner().invoke(main, ["project", "add", str(root), "--name", SLUG])
    assert result.exit_code == 0, result.output
    _cli("plan", "create", "rfc", "--principle", "P")
    _cli("plan", "section", "create", "rfc", "A", "Main")
    entry = Config.load().get_project(SLUG)
    assert entry is not None
    factory, engine = db_for_entry(entry)
    common: dict[str, Any] = {"priority": Priority.LOW, "author": "human:test"}
    with transactional(factory) as s:
        pid = require_project_id(s, SLUG)
        story_service.create_section(s, project_id=pid, key="stock", title="S", author="human:test")
        plan = plan_service.get_by_scope(s, "rfc", project_id=pid)
        assert plan is not None and plan.row_id is not None
        section = plan_service.list_sections(s, plan.row_id, project_id=pid)[0]
        kw: dict[str, Any] = {"project_id": pid, "type": TaskType.CHORE, **common}
        task_service.create(
            s, title="rfc task", plan_id=section.plan_id, section_id=section.row_id, **kw
        )
        for ref in ("US-001", "US-002"):
            story_service.create(
                s, project_id=pid, story_id=ref, narrative=f"<b>{ref}</b>", section_key="stock",
                acted_by=role(s, pid, "Owner"), status=UserStoryStatus.READY, **common,
            )  # fmt: skip
        blocker = task_service.create(s, title="общая", story_id="US-002", **kw)
        task_service.create(
            s, title="ждёт", story_id="US-001", blocked_by=[str(blocker.task_id)], **kw
        )
        for i in range(EXTRA):
            task_service.create(s, title=f"поддержка {i}", module="stock", **kw)
    engine.dispose()
    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as c:
        yield c


def test_profiles_and_reader() -> None:
    for tool in ("queue_list", "queue_move"):
        assert [keep_tool(tool, p) for p in ("full", "standard", "minimal", "agent")] == [
            True, True, False, False,
        ]  # fmt: skip
    assert "queue_list" in READER_TOOLS
    assert "queue_move" not in READER_TOOLS


def _page(client: TestClient) -> str:
    html = client.get(f"/p/{SLUG}/roadmap").text
    return html[html.index('id="work-queue"') : html.index("</section>")]


def _on_page(html: str) -> list[str]:
    return re.findall(r'data-queue-item="([^"]+)"', html)


def test_three_surfaces_show_the_same_queue(client: TestClient) -> None:
    mcp = _tool("queue_list", limit=500)
    cli = json.loads(_cli("queue", "list", "--json"))
    assert cli == mcp["items"]
    assert mcp["total"] == len(cli) == len(HEAD) + EXTRA
    assert _refs(cli)[:3] == HEAD
    assert len(_tool("queue_list", limit=2)["items"]) == 2
    assert json.loads(_cli("queue", "hints", "--json")) == mcp["transfer_hints"]
    assert [h["waiting"] for h in mcp["transfer_hints"]] == ["US-001"]
    table = _cli("queue", "list")
    assert "US-001" in table
    assert "готова" in table and "ready" not in table
    assert {i["status"] for i in cli if i["kind"] == "story"} == {"ready"}  # JSON — как в БД
    assert "передать задачу" in _cli("queue", "hints")

    html = _page(client)
    assert _on_page(html) == _refs(cli)
    assert "Показать ещё 3 из 33" in html
    assert mcp["transfer_hints"][0]["text"] in html
    assert "&lt;b&gt;US-001" in html and "<b>US-001" not in html
    for word in ("история", "RFC", "поддержка", "stock", "открыто 1 из 1", "готова к работе"):
        assert word in html
    assert ">ready<" not in html


def test_move_from_every_surface(client: TestClient) -> None:
    moved = _tool("queue_move", kind="story", ref="US-002", before="plan:rfc")
    assert (moved["ref"], moved["position"]) == ("US-002", 1)
    out = json.loads(_cli("queue", "move", "story:US-001", "--after", "story:US-002", "--json"))
    assert out["position"] == 2
    response = client.post(
        f"/p/{SLUG}/queue/move",
        data={"item": "plan:rfc", "position": "1", "history": "true"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/p/{SLUG}/roadmap?history=1#work-queue"
    assert _on_page(_page(client))[:3] == ["plan:rfc", "story:US-002", "story:US-001"]


def test_refusals_are_readable(client: TestClient) -> None:
    assert "такого нет" in _cli("queue", "move", "story:US-404", "--position", "1", ok=False)
    assert "ровно одна цель" in _cli("queue", "move", "plan:rfc", ok=False)
    with pytest.raises(ValueError, match="такого нет"):
        _tool("queue_move", kind="plan", ref="nope", position=1)
    for item, position, why in (
        ("story:US-404", "1", "такого нет"),
        ("junk", "1", "место очереди"),
        ("plan:rfc", "0", "с 1"),
    ):
        page = client.post(f"/p/{SLUG}/queue/move", data={"item": item, "position": position})
        assert why in page.text, item  # отказ — уведомление на следующей странице
    assert _on_page(_page(client))[:3] == HEAD


def test_overview_shows_ready_work_in_queue_order(client: TestClient) -> None:
    """COR-043: «Готовы к старту» на обзоре проекта — верх той же очереди."""
    last = _tool("queue_list")["items"][-1]
    assert last["title"] == f"поддержка {EXTRA - 1}"
    _cli("queue", "move", f"task:{last['ref']}", "--position", "1")
    page = client.get(f"/p/{SLUG}").text
    ready = page[page.index("Готовы к старту") : page.index("Планы", page.index("Готовы к старту"))]
    titles = list(dict.fromkeys(re.findall(r"rfc task|общая|поддержка \d+", ready)))
    assert titles == [last["title"], "rfc task", "общая", "поддержка 0", "поддержка 1"]
