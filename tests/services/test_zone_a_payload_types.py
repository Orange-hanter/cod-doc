"""Типизированные ответы зоны задач/планов не расходятся с тем, что реально отдаётся."""

from __future__ import annotations

from dataclasses import fields

from mcp.server.fastmcp import FastMCP

from cod_doc.domain.entities import (
    PersonaKind,
    Priority,
    StorySection,
    Task,
    TaskStatus,
    TaskType,
    UserStoryStatus,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.domain.roadmap import QueueItem, TransferHint
from cod_doc.infra.models import PersonaModel
from cod_doc.mcp.tools import persona_tools, story_tools, task_tools
from cod_doc.services import queue_service, serializers
from cod_doc.services.metrics_service import RebuildPayload, RebuildReport
from cod_doc.services.scenario_service import ScenarioCoverage, ScenarioCoveragePayload
from cod_doc.services.story_service import StoryCoveragePayload
from tests._json import as_json


def test_serializer_keys_match_typed_dicts() -> None:
    task = Task(
        project_id=ProjectId(1),
        task_id="T-1",
        plan_id=1,
        section_id=1,
        title="t",
        status=TaskStatus.TODO,
        type=TaskType.FEATURE,
        priority=Priority.LOW,
    )
    persona = PersonaModel(key="k", title="t", kind=PersonaKind.SYSTEM, aliases=[])
    section = StorySection(project_id=ProjectId(1), key="k", title="t", position=0)

    assert set(serializers.task_to_dict(task)) == set(serializers.TaskPayload.__annotations__)
    assert set(serializers.persona_to_dict(persona)) == set(
        serializers.PersonaPayload.__annotations__
    )
    assert set(serializers.story_section_to_dict(section)) == set(
        serializers.StorySectionPayload.__annotations__
    )


def test_payload_converters_cover_every_field() -> None:
    item = QueueItem(**as_json({f.name: None for f in fields(QueueItem)}))
    hint = TransferHint(task="t", owner="o", waiting="w", text="x")
    report = RebuildReport(**{f.name: 0 for f in fields(RebuildReport)})
    coverage = ScenarioCoverage(group_key="g", total=0)

    assert list(queue_service.item_to_payload(item)) == [f.name for f in fields(QueueItem)]
    assert list(queue_service.hint_to_payload(hint)) == [f.name for f in fields(TransferHint)]
    assert set(report.to_payload(dry_run=True)) == set(RebuildPayload.__annotations__)
    assert set(coverage.to_payload()) == set(ScenarioCoveragePayload.__annotations__)
    assert set(coverage.to_payload()) == {f.name for f in fields(ScenarioCoverage)}
    assert "story_id" in StoryCoveragePayload.__annotations__


def test_tool_schema_enums_are_domain_members() -> None:
    mcp = FastMCP("types")
    for module in (task_tools, persona_tools, story_tools):
        module.register(mcp)

    def enum_of(tool: str, param: str) -> set[str]:
        schema = mcp._tool_manager._tools[tool].parameters
        node = schema["properties"][param]
        node = next((n for n in node.get("anyOf", []) if n.get("type") != "null"), node)
        if "$ref" in node:
            node = schema["$defs"][node["$ref"].rsplit("/", 1)[-1]]
        return set(node["enum"])

    for tool, param, enum in [
        ("task_list", "status", TaskStatus),
        ("task_list", "priority", Priority),
        ("task_list", "type", TaskType),
        ("task_create", "priority", Priority),
        ("task_update_status", "new_status", TaskStatus),
        ("story_update_status", "new_status", UserStoryStatus),
        ("story_create", "priority", Priority),
        ("persona_create", "kind", PersonaKind),
    ]:
        assert enum_of(tool, param) == {member.value for member in enum}, (tool, param)
