"""PER-005: CLI ``persona`` и ``story personas`` / ``story create --acted-by`` с ``--json``."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from cod_doc.cli import main
from tests.cli.test_story_sections_cli import NARRATIVE, PROJECT, _init_project

if TYPE_CHECKING:
    from pathlib import Path

    from click.testing import CliRunner


def _ok(runner: CliRunner, *args: str) -> Any:
    r = runner.invoke(main, [*args, "-p", PROJECT, "--json"])
    assert r.exit_code == 0, r.output
    return json.loads(r.output)


def test_persona_commands(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    row = _ok(runner, "persona", "create", "owner", "--title", "Владелец", "--alias", "хозяин")
    assert row["aliases"] == ["хозяин"]
    _ok(runner, "persona", "create", "boss", "--title", "Босс")
    assert _ok(runner, "persona", "update", "boss", "--kind", "internal")["kind"] == "internal"
    assert [r["key"] for r in _ok(runner, "persona", "list")] == ["boss", "owner"]
    assert _ok(runner, "persona", "merge", "boss", "owner")["aliases"] == ["хозяин", "Босс"]
    assert _ok(runner, "persona", "show", "owner")["story_count"] == 0
    _ok(runner, "persona", "create", "temp", "--title", "Временная")
    assert _ok(runner, "persona", "delete", "temp") == {"key": "temp", "deleted": True}

    r = runner.invoke(main, ["persona", "create", "x", "--title", "хозяин", "-p", PROJECT])
    assert r.exit_code == 1
    assert "уже занято" in r.output


def test_story_roles_cli(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    _ok(runner, "persona", "create", "owner", "--title", "Владелец")
    _ok(runner, "persona", "create", "system", "--title", "Система", "--kind", "system")

    create = ["story", "create", "-p", PROJECT, "--narrative", NARRATIVE, "--priority", "high"]
    r = runner.invoke(main, [*create, "--id", "US-001", "--acted-by", "system"])
    assert r.exit_code == 1
    assert "concerns" in r.output
    r = runner.invoke(
        main, [*create, "--id", "US-001", "--acted-by", "Система", "--concerns", "owner"]
    )
    assert r.exit_code == 0, r.output

    shown = _ok(runner, "story", "show", "US-001")
    assert [p["key"] for p in shown["acted_by"]] == ["system"]
    assert [p["key"] for p in shown["concerns"]] == ["owner"]

    out = _ok(runner, "story", "personas", "US-001", "--acted-by", "owner")
    assert [p["key"] for p in out["acted_by"]] == ["owner"]
    assert out["concerns"] == []

    r = runner.invoke(
        main, ["story", "personas", "US-001", "--acted-by", "Владелиц", "-p", PROJECT]
    )
    assert r.exit_code == 1
    assert "Владелец" in r.output
