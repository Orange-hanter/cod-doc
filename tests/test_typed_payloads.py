"""Типизированные ответы не меняют провод: ключи доходят до клиента как есть.

FastMCP и FastAPI прогоняют ответ через pydantic-модель из ``TypedDict``: лишний
ключ там молча выпадает, а отсутствующий ``NotRequired`` превращается в ``null``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from cod_doc.api.deps import set_config
from cod_doc.api.server import app
from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import (
    ContextDepth,
    ContextTargetKind,
    DocumentStatus,
    DocumentType,
    Priority,
    SearchScope,
    Sensitivity,
    UserStoryStatus,
)
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import (
    ModuleModel,
    PlanModel,
    PlanSectionModel,
    ProjectModel,
    TaskModel,
)
from cod_doc.mcp.server import mcp
from cod_doc.services import adr_service, context_service, question_service, story_service
from tests._alembic import run_alembic
from tests._json import as_json
from tests._roles import role

if TYPE_CHECKING:
    from pathlib import Path

PROJECT = "typed"
TARGETS = {
    "document": "guide/intro",
    "task": "TS-001",
    "plan": "typed-plan",
    "module": "M1",
    "question": "Q-001",
    "adr": "ADR-001",
    "story": "US-001",
}


@pytest.fixture
def seeded(tmp_path: Path) -> Any:
    repo = tmp_path / "repo"
    repo.mkdir()
    entry = ProjectEntry(name=PROJECT, path=str(repo))
    Project(entry).init()
    Config.load().add_project(entry)
    db_url = f"sqlite:///{entry.cod_doc_dir / 'state.db'}"
    run_alembic("upgrade", "head", db_url=db_url)
    engine = make_engine(db_url)
    factory = make_session_factory(engine)
    now = datetime.now(UTC)
    with transactional(factory) as session:
        project = ProjectModel(slug=PROJECT, title="T", root_path=str(repo), config_json={})
        session.add(project)
        session.flush()
        pid = project.row_id
        plan = PlanModel(project_id=pid, scope="typed-plan", created=now, last_updated=now)
        session.add(plan)
        session.flush()
        section = PlanSectionModel(
            plan_id=plan.row_id, letter="A", title="Core", slug="A-Core", position=0
        )
        module = ModuleModel(
            project_id=pid, module_id="M1", name="Core", status="active", plan_id=plan.row_id
        )
        session.add_all([section, module])
        session.flush()
        session.add(
            TaskModel(
                project_id=pid,
                task_id="TS-001",
                plan_id=plan.row_id,
                section_id=section.row_id,
                title="Task",
                status="todo",
                type="bug",
                priority="high",
            )
        )
        session.flush()
        question_service.create(
            session,
            project_id=pid,
            title="Q",
            question="?",
            author="human:test",
            question_id="Q-001",
        )
        adr_service.create(
            session,
            project_id=pid,
            title="Decision",
            author="human:test",
            adr_id="ADR-001",
        )
        story_service.create(
            session,
            project_id=pid,
            story_id="US-001",
            acted_by=role(session, pid, "user"),
            narrative="As a user",
            priority=Priority.MEDIUM,
            status=UserStoryStatus.DRAFT,
            author="human:test",
            acceptance=["first"],
        )
    yield factory, pid
    engine.dispose()


async def _call(name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Ответ тула; ``structuredContent`` обязан совпасть с тем, что вернула функция."""
    content, structured = as_json(await mcp.call_tool(name, args))
    if mcp._tool_manager._tools[name].fn_metadata.wrap_output:
        structured = structured["result"]
    assert json.loads(content[0].text) == structured, name
    return structured


@pytest.mark.anyio
async def test_document_and_catalog_payloads_reach_client_unchanged(seeded: Any) -> None:
    created = await _call(
        "doc_create",
        {
            "project": PROJECT,
            "doc_key": "guide/intro",
            "type": "guide",
            "status": "draft",
            "title": "Intro",
        },
    )
    assert "dry_run" not in created
    args = {"project": PROJECT, "doc_key": "guide/intro"}
    await _call(
        "doc_add_section", {**args, "anchor": "a", "heading": "A", "level": 2, "body": "text"}
    )
    plain = await _call("doc_get", args)
    assert "sections" not in plain
    assert (await _call("doc_get", {**args, "include_sections": True}))["sections"]
    await _call("doc_update_status", {**args, "status": "active"})
    await _call("doc_drift", {"project": PROJECT, "doc_key": "guide/intro"})
    await _call("doc_restore_titles", {"project": PROJECT})
    await _call("doc_tree_get", {"project": PROJECT})
    await _call("doc_tree_init", {"project": PROJECT})
    await _call("doc_node_health_get", {"project": PROJECT})
    await _call("doc_node_health_sync", {"project": PROJECT, "dry_run": True})
    await _call("capabilities", {})
    await _call("tool_describe", {"name": "doc_get"})
    await _call("tool_describe", {"name": "nope"})
    await _call("tools_diff", {"since": "no-such-snapshot"})


@pytest.mark.anyio
async def test_doc_list_carries_tree_section_and_body_heading(seeded: Any) -> None:
    preambles = {
        "guide/banner": "> Черновик\n\n```sh\n# не заголовок\n```\n\n# Домен «Пульт» ##\n\nТекст",
        "guide/plain": "Текст",
        # Прежняя регулярка парсера на такой строке уходила в минуты (DEBT-117).
        "guide/long": "# а" + " " * 20_000 + "б",
    }
    for key, preamble in preambles.items():
        await _call(
            "doc_create",
            {
                "project": PROJECT,
                "doc_key": key,
                "type": "guide",
                "status": "draft",
                "title": key,
                "preamble": preamble,
            },
        )
    await _call("doc_tree_init", {"project": PROJECT})
    await _call(
        "doc_set_node", {"project": PROJECT, "doc_key": "guide/banner", "node_key": "entry"}
    )
    await _call(
        "doc_node_create",
        {"project": PROJECT, "node_key": "howto", "title": "Как сделать", "parent_key": "entry"},
    )
    tree = await _call("doc_tree_get", {"project": PROJECT})
    parents = {n["node_key"]: n["parent_key"] for n in tree["nodes"]}
    assert (parents["howto"], parents["entry"]) == ("entry", None)
    for tool in ("doc_list", "ctx_docs"):
        # Список приходит блоком на элемент, поэтому читаем structuredContent.
        _, structured = as_json(await mcp.call_tool(tool, {"project": PROJECT}))
        rows = {d["doc_key"]: d for d in structured["result"]}
        assert (rows["guide/banner"]["node"], rows["guide/banner"]["heading"]) == (
            "entry",
            "Домен «Пульт»",
        )
        assert (rows["guide/plain"]["node"], rows["guide/plain"]["heading"]) == (None, None)


@pytest.mark.anyio
@pytest.mark.parametrize("kind", list(ContextTargetKind))
@pytest.mark.parametrize("depth", [ContextDepth.L0, ContextDepth.L1, ContextDepth.L2])
async def test_context_package_survives_mcp_and_rest(
    seeded: Any, kind: ContextTargetKind, depth: ContextDepth
) -> None:
    await _call(
        "doc_create",
        {
            "project": PROJECT,
            "doc_key": "guide/intro",
            "type": "guide",
            "status": "draft",
            "title": "Intro",
        },
    )
    factory, pid = seeded
    repo = Config.load().get_project(PROJECT)
    assert repo is not None
    master = repo.master_path.read_text(encoding="utf-8")
    with transactional(factory) as session:
        with_master, bare = (
            context_service.context_get(
                session,
                pid,
                kind.value,
                TARGETS[kind.value],
                depth=depth.value,
                master_content=content,
            )
            for content in (master, None)
        )
    args = {
        "project": PROJECT,
        "target_kind": kind.value,
        "target_id": TARGETS[kind.value],
        "depth": depth.value,
    }
    via_mcp = await _call("context_get", args)
    set_config(Config.load())
    response = TestClient(app).get(f"/api/v1/projects/{PROJECT}/context", params=args)
    assert response.status_code == 200, response.text
    via_rest = response.json()
    for part in ("target_summary", "core", "related", "hints"):
        assert via_mcp[part] == with_master[part], part
        assert via_rest[part] == bare[part], part


@pytest.mark.parametrize(
    ("tool", "param", "enum"),
    [
        ("context_get", "target_kind", ContextTargetKind),
        ("context_get", "depth", ContextDepth),
        ("ctx_search", "scope", SearchScope),
        ("doc_create", "type", DocumentType),
        ("doc_create", "status", DocumentStatus),
        ("doc_create", "sensitivity", Sensitivity),
        ("doc_update_status", "status", DocumentStatus),
    ],
)
def test_tool_schema_enum_is_the_domain_enum(tool: str, param: str, enum: type) -> None:
    schema = mcp._tool_manager._tools[tool].parameters
    prop = schema["properties"][param]
    ref = next(p for p in [prop, *prop.get("anyOf", [])] if "$ref" in p)["$ref"]
    assert schema["$defs"][ref.rsplit("/", 1)[1]]["enum"] == [m.value for m in as_json(enum)]
