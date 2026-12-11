"""PER-005: анти-drift — мутация в ``persona_service`` обязана быть на MCP и CLI.

RFC 42 §3.4. Механика — общая с ``test_plan_mutation_surface_parity.py``,
живёт в ``tests/services/_surface_parity.py``: мутации обнаруживаются из AST
по записи в audit-trail (``persona_service._emit`` → ``emit_for_write``).
``surface_debt`` и ``internal_only`` пусты: паритет полный.
"""

from __future__ import annotations

import pytest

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
    name="persona_service",
    known_mutations=frozenset({"create", "update", "merge", "delete"}),
    known_reads=frozenset({"get", "list_for_project"}),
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
    """Новая write-функция в persona_service роняет тест, пока её не впишут в спеку."""
    assert _surface_parity.discovered_mutations(SPEC) == {"create", "update", "merge", "delete"}


def test_leaky_surface_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверка не зеленеет на дырявой поверхности: CLI без ``merge``."""
    original = _surface_parity.surface_members

    def leaky(surface: str, spec: ServiceSpec) -> set[str]:
        members = original(surface, spec)
        if surface == "cli":
            members.discard("merge")
        return members

    monkeypatch.setattr(_surface_parity, "surface_members", leaky)
    with pytest.raises(AssertionError, match="merge"):
        check_every_mutation_is_exposed(SPEC)
