"""COR-040: анти-drift — мутация в ``milestone_service`` обязана быть на MCP и CLI.

Механика — общая с ``test_plan_mutation_surface_parity.py``,
живёт в ``tests/services/_surface_parity.py``: мутации обнаруживаются из AST
по записи в audit-trail (``milestone_service._log`` → ``write_revision_and_emit_event``).
``surface_debt`` и ``internal_only`` пусты: паритет полный.
"""

from __future__ import annotations

from . import _surface_parity
from ._surface_parity import (
    ServiceSpec,
    check_allowlists_carry_a_justification,
    check_discovery_finds_known_mutations,
    check_every_mutation_is_exposed,
    check_spec_resolves_to_real_sources,
    check_surface_debt_ratchet_is_current,
)

SPEC = ServiceSpec(
    name="milestone_service",
    known_mutations=frozenset({"create", "update", "delete"}),
    known_reads=frozenset({"list_for_project"}),
)


def test_spec_resolves_to_real_sources() -> None:
    check_spec_resolves_to_real_sources(SPEC)


def test_discovery_finds_the_known_mutations() -> None:
    check_discovery_finds_known_mutations(SPEC)


def test_every_mutation_is_exposed_on_mcp_and_cli() -> None:
    check_every_mutation_is_exposed(SPEC)


def test_surface_debt_ratchet_is_current() -> None:
    check_surface_debt_ratchet_is_current(SPEC)


def test_allowlists_carry_a_justification() -> None:
    check_allowlists_carry_a_justification(SPEC)


def test_discovered_mutations_exact() -> None:
    """Новая write-функция в milestone_service роняет тест, пока её не впишут в спеку."""
    assert _surface_parity.discovered_mutations(SPEC) == {"create", "update", "delete"}
