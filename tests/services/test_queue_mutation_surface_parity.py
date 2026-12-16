"""COR-033: ``queue_service.move`` выставлена на MCP и CLI; механика — ``_surface_parity.py``."""

from __future__ import annotations

from ._surface_parity import (
    ServiceSpec,
    check_allowlists_carry_a_justification,
    check_discovery_finds_known_mutations,
    check_every_mutation_is_exposed,
    check_spec_resolves_to_real_sources,
    surface_members,
)

# `enter` пишет ранг, а ревизию и событие несёт вызывающий: детектор считает её чтением.
SPEC = ServiceSpec(
    name="queue_service",
    known_mutations=frozenset({"move"}),
    known_reads=frozenset({"items", "transfer_hints", "story_owners", "enter"}),
)


def test_mutations_are_exposed_on_mcp_and_cli() -> None:
    check_spec_resolves_to_real_sources(SPEC)
    check_discovery_finds_known_mutations(SPEC)
    check_every_mutation_is_exposed(SPEC)
    check_allowlists_carry_a_justification(SPEC)


def test_reads_are_exposed_too() -> None:
    for surface in ("mcp", "cli"):
        assert {"items", "transfer_hints"} <= surface_members(surface, SPEC)
