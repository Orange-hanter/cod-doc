"""MCP `story_section_*`: границы, слияние и удаление модуля (COR-030)."""

from __future__ import annotations

import pytest

from tests.test_relation_tools import _t, project  # noqa: F401 — фикстура проекта


def test_update_distinguishes_omitted_from_cleared(project: str) -> None:  # noqa: F811
    _t("story_section_create")(
        project=project, key="stock", title="Запасы", responsibility="r", out_of_scope="o"
    )
    got = _t("story_section_update")(project=project, key="stock", out_of_scope="")
    assert (got["title"], got["responsibility"], got["out_of_scope"]) == ("Запасы", "r", None)
    listed = _t("story_section_list")(project=project)
    assert listed == [{**got, "stories": 0}]
    with pytest.raises(ValueError, match="Document 'nope' not found"):
        _t("story_section_update")(project=project, key="stock", spec_doc_key="nope")


def test_merge_and_delete(project: str) -> None:  # noqa: F811
    for key in ("stock", "supply"):
        _t("story_section_create")(project=project, key=key, title=key, responsibility=key)
    _t("story_set_section")(project=project, story_id="US-007", key="stock")
    with pytest.raises(ValueError, match="1 stories"):
        _t("story_section_delete")(project=project, key="stock")

    merged = _t("story_section_merge")(project=project, source_key="stock", target_key="supply")
    assert merged["moved_story_ids"] == ["US-007"]
    assert merged["source"]["responsibility"] == "stock"
    _t("story_set_section")(project=project, story_id="US-007", key=None)
    assert _t("story_section_delete")(project=project, key="supply")["deleted"]["key"] == "supply"
    with pytest.raises(ValueError, match="Section 'stock' not found"):
        _t("story_section_merge")(project=project, source_key="stock", target_key="supply")
