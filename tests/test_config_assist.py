"""ASI-012: секция assist в Config."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cod_doc import config as cfgmod

if TYPE_CHECKING:
    from pathlib import Path


def test_assist_settings_defaults() -> None:
    a = cfgmod.Config().assist
    assert (a.max_steps, a.max_clarify, a.history_turns, a.read_tokens) == (8, 1, 6, 4000)
    assert (a.max_pending, a.max_access_level, a.proposal_ttl_hours) == (10, "draft", 48)
    assert (a.call_timeout_s, a.turn_deadline_s, a.heartbeat_stale_s) == (90, 300, 120)
    b = a.budget
    assert (b.tokens_per_turn, b.tokens_per_day) == (100_000, 2_000_000)
    assert (b.tokens_per_member_day, b.tokens_per_member_day_weak) == (1_000_000, 300_000)
    assert b.reserve == 4000
    assert a.retention.steps_days == 30


def test_assist_budget_defaults_match_bench() -> None:
    """Калибровка ASI-043 (docs/system/audit/2026-11-30-assist-bench.md)."""
    b = cfgmod.Config().assist.budget
    assert b.tokens_per_turn == 100_000
    assert b.tokens_per_day == 2_000_000
    assert b.tokens_per_member_day == 1_000_000
    assert b.tokens_per_member_day_weak == 300_000


def test_assist_yaml_overrides_one_field(isolated_cod_doc_home: Path) -> None:
    cfgmod.Config.clear_cache()
    cfgmod.config_file().write_text(
        "assist:\n  budget:\n    tokens_per_day: 1000\n", encoding="utf-8"
    )
    a = cfgmod.Config.load().assist
    assert a.budget.tokens_per_day == 1000
    assert a.budget.tokens_per_turn == 100_000


def test_assist_settings_survive_save_load(isolated_cod_doc_home: Path) -> None:
    cfgmod.Config.clear_cache()
    c = cfgmod.Config()
    c.assist.max_steps = 3
    c.assist.budget.reserve = 7
    c.save()
    a = cfgmod.Config.load().assist
    assert (a.max_steps, a.budget.reserve) == (3, 7)
