"""ASI-031: анти-drift — мутация в ``assist_service`` обязана быть на MCP и CLI (RFC 37 §17).

Ассистент пишет события через собственный модуль ``audit`` (``audit.emit_*``), поэтому
спека добавляет эти вызовы в распознаваемые (``extra_audit_calls``). Функции, которые
журнала не пишут вовсе (``cancel``, ``context_set``), детектор не видит — для них
``test_explicit_mutations_are_exposed``. ``turn_run`` пишет событие через ``loop`` (другой
файл пакета; разбор call-graph не выходит за файл) и детектором не находится.

Механика — общая, ``tests/services/_surface_parity.py``.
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

_AUDIT = "запись журнала аудита ассистента: её зовут операции сервиса, отдельного действия нет"
SPEC = ServiceSpec(
    name="assist_service",
    known_mutations=frozenset({"open", "close", "policy_set"}),
    known_reads=frozenset({"get", "list_sessions", "gaps", "policy_get"}),
    extra_audit_calls=frozenset(
        {"audit.emit", "audit.emit_turn", "audit.emit_opened", "audit.emit_closed"}
    ),
    internal_only={
        "emit": _AUDIT,
        "emit_turn": _AUDIT,
        "emit_opened": _AUDIT,
        "emit_closed": _AUDIT,
        "recover_registered": (
            "восстановление прерванных ходов при старте процесса (ASI-047/088): зовут lifespan "
            "веба и MCP-сервера, а не пользователь; команды в CLI у него нет и не нужно"
        ),
        "turn_start": (
            "первая половина хода: поверхности зовут turn (CLI, MCP wait=True) или turn_start "
            "(MCP wait=False); выставленность проверяет test_explicit_mutations_are_exposed"
        ),
        "recover_interrupted": (
            "восстановление после рестарта: зовут turn_start, старт демона MCP и рутина "
            "assist_sweep; отдельной операции пользователя нет"
        ),
        "sweep": "ретеншн: исполняет рутина assist_sweep, вручную — routine_run_now",
        "abort": (
            "Ctrl+C в CLI: исполнитель хода (процесс) уже мёртв и ход закрывается сразу; "
            "MCP-демон живой и отменяет ход флагом через cancel"
        ),
    },
)

#: Не пишут журнал — детектор их не видит; обязаны быть на обеих поверхностях.
#: ``turn_start`` засчитывается и через ``turn`` (``turn`` = ``turn_start`` + ``turn_run``).
EXPLICIT_MUTATIONS = {
    "turn_start": {"turn", "turn_start"},
    "cancel": {"cancel"},
    "context_set": {"context_set"},
}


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
    """Новая write-функция в assist_service роняет тест, пока её не впишут в спеку."""
    assert _surface_parity.discovered_mutations(SPEC) == {
        "open",
        "close",
        "policy_set",
        "turn_start",
        "recover_interrupted",
        "recover_registered",
        "sweep",
        "abort",
        "emit",
        "emit_turn",
        "emit_opened",
        "emit_closed",
    }


def test_explicit_mutations_are_exposed() -> None:
    missing = {
        (name, surface)
        for name, accepted in EXPLICIT_MUTATIONS.items()
        for surface in ("mcp", "cli")
        if not accepted & _surface_parity.surface_members(surface, SPEC)
    }
    assert not missing, f"не выставлены на поверхности: {sorted(missing)}"


def test_leaky_surface_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверка не зеленеет на дырявой поверхности: CLI без ``close`` и без ``cancel``."""
    original = _surface_parity.surface_members

    def leaky(surface: str, spec: ServiceSpec) -> set[str]:
        members = original(surface, spec)
        if surface == "cli":
            members -= {"close", "cancel"}
        return members

    monkeypatch.setattr(_surface_parity, "surface_members", leaky)
    with pytest.raises(AssertionError, match="close"):
        check_every_mutation_is_exposed(SPEC)
    with pytest.raises(AssertionError, match="cancel"):
        test_explicit_mutations_are_exposed()
