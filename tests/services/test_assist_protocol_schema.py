"""ASI-020: схема в SKILL.md и JSON-схема совпадают с кодом."""

from __future__ import annotations

import shutil
from typing import TYPE_CHECKING, Any

from cod_doc.domain.entities import AssistMode
from cod_doc.services.assist_service import protocol as p
from tests._json import as_json

if TYPE_CHECKING:
    from pathlib import Path

START, END = "<!-- assist-action-schema -->", "<!-- /assist-action-schema -->"


def _block(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    return text.split(START, 1)[1].split(END, 1)[0].strip()


def test_skill_schema_block_matches_code() -> None:
    assert _block(p.SKILL_PATH) == p.schema_text().strip()


def test_write_rewrites_block(tmp_path: Path) -> None:
    copy = tmp_path / "SKILL.md"
    shutil.copy(p.SKILL_PATH, copy)
    copy.write_text(
        copy.read_text(encoding="utf-8").replace(p.schema_text().strip(), "устарело"),
        encoding="utf-8",
    )
    assert p.run(["--check"], copy) == 1
    assert p.run(["--write"], copy) == 0
    assert _block(copy) == p.schema_text().strip()
    assert p.run(["--check"], copy) == 0


def _walk(node: Any) -> list[dict[str, Any]]:
    if isinstance(node, dict):
        return [node] + [x for v in node.values() for x in _walk(v)]
    if isinstance(node, list):
        return [x for v in node for x in _walk(v)]
    return []


def test_json_schema_has_five_variants_and_limits() -> None:
    schema = p.action_json_schema()
    nodes = _walk(schema)
    consts = {
        n["properties"]["action"]["const"] for n in nodes if "action" in n.get("properties", {})
    }
    assert consts == set(p.ACTION_NAMES)
    assert {4, 5}.issubset({n["maxItems"] for n in nodes if "maxItems" in n})
    assert {300, 120, 600}.issubset({n["maxLength"] for n in nodes if "maxLength" in n})
    only = as_json(
        p.action_json_schema(
            p.Allowed(frozenset({"ask"}), frozenset(), frozenset(), AssistMode.DISCUSS)
        )
    )
    assert len(only["oneOf"]) == 1
