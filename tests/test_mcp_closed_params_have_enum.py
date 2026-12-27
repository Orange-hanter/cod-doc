"""Параметр MCP-тула с закрытым словарём несёт ``enum`` в JSON-схеме (DEBT-079).

Без ``enum`` агент узнаёт допустимые значения только из докстринга, а опечатка
доходит до сервиса. Открытый словарь — запись в ``OPEN`` с причиной.
"""

from __future__ import annotations

import pytest

from cod_doc.domain.entities import (
    AFFECTS_FILES_MODES,
    DocumentStatus,
    DocumentType,
    PersonaKind,
    Priority,
    ScenarioKind,
    Sensitivity,
    TaskStatus,
    TaskType,
)
from cod_doc.domain.roadmap import QueueItemKind
from cod_doc.mcp.server import mcp
from cod_doc.services.plan_service import DerivedStatus
from tests._json import as_json

CLOSED_NAMES = frozenset(
    {
        "access_level", "actor_kind", "affects_files_mode", "approval_type", "catch_up", "concurrency", "direction",
        "entity_kind", "from_kind", "kind", "linked_kind", "mode", "new_status", "on_finding",
        "priority", "scope_kind", "sensitivity", "status", "target_kind", "to_kind", "trigger",
        "type",
    }
)  # fmt: skip

#: (тул, параметр) → почему словарь открыт. Список только сокращается.
OPEN: dict[tuple[str, str], str] = {
    ("relate", "type"): "типы заводит проект через relation_type_define",
    ("unrelate", "type"): "типы заводит проект через relation_type_define",
    ("activity_list", "kind"): "виды событий добавляет каждый write-сервис",
    ("activity_list", "scope_kind"): "вид области задаёт write-сервис, перечисления нет",
}


type Schema = dict[str, object]


def _enum(schema: Schema, defs: dict[str, Schema]) -> list[object] | None:
    """Значения ``enum`` параметра, в том числе за ``$ref``, ``anyOf`` и ``items``."""
    if "enum" in schema:
        return list(as_json(schema)["enum"])
    if "$ref" in schema:
        return _enum(defs[str(schema["$ref"]).rsplit("/", 1)[1]], defs)
    nested = [*as_json(schema).get("anyOf", []), *([schema["items"]] if "items" in schema else [])]
    return next((found for part in nested if (found := _enum(part, defs)) is not None), None)


async def _closed_params() -> dict[tuple[str, str], list[object] | None]:
    return {
        (tool.name, name): _enum(schema, tool.inputSchema.get("$defs", {}))
        for tool in await mcp.list_tools()
        for name, schema in tool.inputSchema.get("properties", {}).items()
        if name in CLOSED_NAMES
    }


async def test_closed_params_carry_enum() -> None:
    params = await _closed_params()
    missing = {key for key, values in params.items() if values is None}
    assert missing - OPEN.keys() == set()
    assert OPEN.keys() - missing == set(), "записи OPEN, которые больше не нужны"


@pytest.mark.parametrize(
    ("tool", "param", "vocabulary"),
    [
        ("task_create", "type", TaskType),
        ("task_create", "priority", Priority),
        ("task_update", "priority", Priority),
        ("task_update", "affects_files_mode", AFFECTS_FILES_MODES),
        ("task_update_status", "new_status", TaskStatus),
        ("doc_create", "type", DocumentType),
        ("doc_create", "status", DocumentStatus),
        ("doc_create", "sensitivity", Sensitivity),
        ("plan_list", "status", DerivedStatus),
        ("persona_create", "kind", PersonaKind),
        ("scenario_create", "kind", ScenarioKind),
        ("queue_move", "kind", QueueItemKind),
    ],
)
async def test_enum_equals_the_domain_vocabulary(tool: str, param: str, vocabulary) -> None:
    params = await _closed_params()
    assert params[tool, param] == [str(value) for value in vocabulary]


async def test_task_status_aliases_stay_in_the_schema() -> None:
    """``pending`` и ``in-progress`` принимались и раньше (STATUS_ALIASES)."""
    params = await _closed_params()
    assert {"pending", "in-progress", "in_progress"} <= set(params["task_list", "status"] or [])


async def test_every_output_schema_is_an_object() -> None:
    """MCP требует ``type: object`` в корне; иначе клиент отвергает весь ``tools/list``."""
    bad = [t.name for t in await mcp.list_tools() if (t.outputSchema or {}).get("type") != "object"]
    assert bad == []


@pytest.mark.parametrize(
    ("tool", "param"),
    [
        ("task_list", "status"),
        ("task_list", "priority"),
        ("task_list", "type"),
        ("question_list", "status"),
        ("question_list", "priority"),
        ("approval_list", "status"),
        ("approval_list", "approval_type"),
        ("finding_list", "status"),
        ("activity_list", "actor_kind"),
        ("assist_list", "target_kind"),
        ("assist_turn", "target_kind"),
        ("assist_policy_set", "access_level"),
        ("question_update", "priority"),
    ],
)
def test_empty_string_means_not_given(tool: str, param: str) -> None:
    """Агенты заполняют необязательные поля пустой строкой."""
    model = mcp._tool_manager._tools[tool].fn_metadata.arg_model
    required = {name: "x" for name, field in model.model_fields.items() if field.is_required()}
    parsed = model.model_validate({**required, param: ""})
    assert getattr(parsed, param) is None
