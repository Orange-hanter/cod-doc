"""PCA-003: skill.list / skill.get MCP tools — catalog of cod_doc/skills/."""

from __future__ import annotations

from cod_doc.mcp.tools.skill_tools import (
    SKILLS_ROOT,
    _parse_frontmatter,
    get_skill_record,
    iter_skill_records,
)

# --------------------------------------------------------------------------- #
# Frontmatter parser                                                            #
# --------------------------------------------------------------------------- #


def test_parse_frontmatter_extracts_top_level_keys() -> None:
    raw = "---\nname: foo\ndescription: bar baz\n---\n\nbody\n"
    meta, body = _parse_frontmatter(raw)
    assert meta == {"name": "foo", "description": "bar baz"}
    assert body == "body\n"


def test_parse_frontmatter_handles_pipe_block_scalar() -> None:
    raw = "---\nname: x\ndescription: |\n  multi-line\n  description\n---\n\nbody\n"
    meta, body = _parse_frontmatter(raw)
    assert meta["name"] == "x"
    assert "multi-line" in meta["description"]
    assert "description" in meta["description"]
    assert body == "body\n"


def test_parse_frontmatter_no_fence_returns_empty_meta() -> None:
    raw = "no frontmatter\nbody\n"
    meta, body = _parse_frontmatter(raw)
    assert meta == {}
    assert body == raw


# --------------------------------------------------------------------------- #
# Catalog walking                                                              #
# --------------------------------------------------------------------------- #


def test_iter_skill_records_includes_orchestrator_base_skill() -> None:
    """The orchestrator base skill (PCA-001) is always present in cod_doc/."""
    records = iter_skill_records()
    names = [r["name"] for r in records]
    assert "orchestrator" in names


def test_iter_skill_records_returns_sorted_unique() -> None:
    records = iter_skill_records()
    names = [r["name"] for r in records]
    assert names == sorted(names)
    assert len(names) == len(set(names))


def test_iter_skill_records_paths_resolve_against_repo(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Every reported `path` must resolve to an existing file."""
    records = iter_skill_records()
    repo_root = SKILLS_ROOT.parent.parent
    for r in records:
        target = repo_root / r["path"]
        assert target.is_file(), f"missing file: {target}"


# --------------------------------------------------------------------------- #
# Single skill fetch                                                            #
# --------------------------------------------------------------------------- #


def test_get_skill_record_returns_full_body_for_orchestrator() -> None:
    rec = get_skill_record("orchestrator")
    assert rec is not None
    assert rec["name"] == "orchestrator"
    # Body is the markdown after the frontmatter — must contain known sections.
    assert "Snowball Protocol" in rec["body"]
    assert "Fail-Fast" in rec["body"]
    assert "self_check" in rec["body"]


def test_get_skill_record_unknown_returns_none() -> None:
    assert get_skill_record("does-not-exist") is None


def test_skill_loader_relocated_to_core_and_reexported() -> None:
    """STB-022: catalog loaders live in core.skills; skill_tools re-exports them."""
    from cod_doc.core.skills import iter_skill_records as core_fn
    from cod_doc.mcp.tools import skill_tools

    assert skill_tools.iter_skill_records is core_fn
    recs = core_fn()
    assert isinstance(recs, list)
    assert all({"name", "description", "path"} <= r.keys() for r in recs)


# --------------------------------------------------------------------------- #
# internal: true (ASI-015)                                                      #
# --------------------------------------------------------------------------- #


def test_internal_skill_is_hidden_from_catalog() -> None:
    assert "assist" not in {r["name"] for r in iter_skill_records()}
    internal = [r for r in iter_skill_records(include_internal=True) if r["name"] == "assist"]
    assert internal
    assert internal[0]["internal"] is True


def test_internal_skill_not_served_outside() -> None:
    from cod_doc.services import skill_service

    assert get_skill_record("assist") is None
    assert skill_service.get_skill("assist") is None
    assert skill_service.get_skill_body("assist") is None
    assert "assist" not in {r["name"] for r in skill_service.list_skills()}
    rec = get_skill_record("assist", include_internal=True)
    assert rec is not None
    assert rec["body"]
