"""PER-004: CLI ``story tag`` и теги в ``story show --json``."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from cod_doc.cli import main
from tests.cli.test_story_sections_cli import PROJECT, _init_project, _make_story

if TYPE_CHECKING:
    from pathlib import Path


def test_story_tag_replaces_and_shows(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    _make_story(runner)

    r = runner.invoke(
        main, ["story", "tag", "US-001", "Market:RU", "legal:entity", "-p", PROJECT, "--json"]
    )
    assert r.exit_code == 0, r.output
    assert json.loads(r.output) == {"story_id": "US-001", "tags": ["legal:entity", "market:ru"]}

    r = runner.invoke(main, ["story", "show", "US-001", "-p", PROJECT, "--json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["tags"] == ["legal:entity", "market:ru"]

    r = runner.invoke(main, ["story", "tag", "US-001", "--clear", "-p", PROJECT, "--json"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["tags"] == []


def test_story_tag_needs_tags_or_clear_and_rejects_invalid(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    _make_story(runner)
    assert runner.invoke(main, ["story", "tag", "US-001", "-p", PROJECT]).exit_code == 1
    r = runner.invoke(main, ["story", "tag", "US-001", "x", "--clear", "-p", PROJECT])
    assert r.exit_code == 1
    r = runner.invoke(main, ["story", "tag", "US-001", "рынок", "-p", PROJECT])
    assert r.exit_code == 1
    assert "неверный тег" in r.output
