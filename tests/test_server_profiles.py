"""PCA-951: --profile minimal | standard | full — control tool surface."""

from __future__ import annotations

import pytest

from cod_doc.mcp import server as mcp_server
from cod_doc.mcp.profile_counts import catalog
from cod_doc.mcp.profiles import (
    AGENT_TOOLS,
    LEGACY_TOOLS,
    MINIMAL_TOOLS,
    keep_tool,
)


@pytest.fixture(autouse=True)
def _reset_profile():
    """Each test starts with a fresh full-surface registration.

    The server module is loaded once at import time with all tools
    registered. Tests in this file mutate `mcp._tool_manager._tools`
    via apply_profile, so we snapshot before and restore after.
    """
    snapshot = dict(mcp_server.mcp._tool_manager._tools)
    yield
    mcp_server.mcp._tool_manager._tools.clear()
    mcp_server.mcp._tool_manager._tools.update(snapshot)
    mcp_server._ACTIVE_PROFILE = "full"


def _registered_names() -> set[str]:
    return set(mcp_server.mcp._tool_manager._tools.keys())


def test_full_profile_keeps_all_tools() -> None:
    pre = len(_registered_names())
    stats = mcp_server.apply_profile("full")
    assert stats["dropped"] == 0
    assert stats["kept"] == pre


def test_minimal_profile_exposes_only_minimal_set() -> None:
    mcp_server.apply_profile("minimal")
    names = _registered_names()
    # Subset relation: only minimal tools, no legacy.
    assert names <= MINIMAL_TOOLS, (
        f"minimal profile exposed non-minimal tools: {sorted(names - MINIMAL_TOOLS)}"
    )
    # All declared minimal tools that exist in the catalog should survive.
    MINIMAL_TOOLS & set(_registered_names()) | MINIMAL_TOOLS
    # We expect at least the core 10 cold-start tools to be present.
    assert {"capabilities", "skill_list", "task_create", "context_get"} <= names


def test_standard_profile_drops_legacy() -> None:
    mcp_server.apply_profile("standard")
    names = _registered_names()
    # No legacy tool should remain.
    leaks = LEGACY_TOOLS & names
    assert not leaks, f"standard profile leaks legacy tools: {sorted(leaks)}"
    # But DB-backed tools should remain.
    assert "task_create" in names
    assert "doc_create" in names


def test_invalid_profile_raises() -> None:
    with pytest.raises(ValueError, match="Unknown profile"):
        mcp_server.apply_profile("custom-evil")


async def test_capabilities_reports_active_profile() -> None:
    mcp_server.apply_profile("standard")
    capabilities = mcp_server.mcp._tool_manager._tools["capabilities"].fn
    result = await capabilities()
    assert result["profile"] == "standard"


def test_default_profile_is_agent() -> None:
    """Cycle-5 change: default --profile is 'agent' (was 'standard' in cycle-4).

    Agent profile gives AI clients a 6-tool task-centric surface where each
    call returns a self-sufficient payload. Standard/full remain available
    for admin/CLI/web integrations.
    """
    import os as _os
    from unittest.mock import patch

    with patch.dict(_os.environ, {}, clear=False):
        _os.environ.pop("COD_DOC_PROFILE", None)
        from click.testing import CliRunner

        from cod_doc.mcp.server import main

        runner = CliRunner()
        result = runner.invoke(main, ["--help"])
        assert "default: agent" in result.output, (
            f"--profile must default to 'agent' (cycle-5). Help output:\n{result.output}"
        )


def test_keep_tool_pure_logic() -> None:
    assert keep_tool("task_create", "full") is True
    assert keep_tool("task_create", "standard") is True
    assert keep_tool("task_create", "minimal") is True
    assert keep_tool("run_agent_once", "standard") is False
    assert keep_tool("run_agent_once", "minimal") is False
    assert keep_tool("run_agent_once", "full") is True
    assert keep_tool("plan_audit", "minimal") is False
    assert keep_tool("plan_audit", "standard") is True


# DEBT-001: числа профилей здесь больше не дублируются. Документированные
# значения сверяет и переписывает cod_doc.mcp.profile_counts
# (tests/test_profile_counts_prose.py); литерал здесь был третьей ручной копией.


# Admin-tier SYM-006D names: PR-gate and finding triage. These stay out of
# both explicit allowlists (agent, minimal).
SYM_006D_ADMIN_TOOLS = {
    "finding_list",
    "finding_get",
    "finding_promote",
    "finding_dismiss",
    "ctx_drift_gate",
}

# RFC 25 §3.2/§3.5 (CUR-008 + CUR-016): the curator tools that live in the
# default `agent` allowlist — the doc-curator reads its card, searches and
# reads drift instead of picking tasks. `minimal` keeps its own allowlist
# and still excludes them.
RFC25_CURATOR_CTX_TOOLS = {
    "ctx_search",
    "ctx_drift",
    "curator_next",
}

# CUR-016: `ctx_docs` left the agent allowlist to make room for
# `curator_next` (the count stays 6). It is still registered and still
# reachable on standard/full — a raw document listing is a weaker answer to
# "what do I do now" than the card, not a removed capability.
CUR016_DEMOTED_TOOLS = {"ctx_docs"}


def test_sym006d_keep_tool_logic() -> None:
    """SYM-006D / RFC 22 + RFC 25 §3.2: where the new names are exposed.

    Admin-tier names (finding_*, ctx_drift_gate) appear in standard+full
    only — minimal and agent are explicit allowlists, so they must not
    leak into them. The curator ctx tools are in agent since CUR-008 but
    still not in minimal; standard inherits everything non-legacy.
    """
    for name in SYM_006D_ADMIN_TOOLS:
        assert keep_tool(name, "full") is True
        assert keep_tool(name, "standard") is True
        assert keep_tool(name, "minimal") is False
        assert keep_tool(name, "agent") is False

    for name in RFC25_CURATOR_CTX_TOOLS:
        assert keep_tool(name, "full") is True
        assert keep_tool(name, "standard") is True
        assert keep_tool(name, "minimal") is False
        assert keep_tool(name, "agent") is True

    for name in CUR016_DEMOTED_TOOLS:
        assert keep_tool(name, "full") is True
        assert keep_tool(name, "standard") is True
        assert keep_tool(name, "minimal") is False
        assert keep_tool(name, "agent") is False


# RFC 39 §3.7: the graph readers are part of the curator surface, the writers are not.
RFC39_READ_TOOLS = {"relations", "relation_types"}
RFC39_WRITE_TOOLS = {
    "relate",
    "unrelate",
    "relation_type_define",
    "relation_type_deprecate",
    "relation_verify",
}


def test_rfc39_relation_tools_per_profile() -> None:
    for name in RFC39_READ_TOOLS | RFC39_WRITE_TOOLS:
        assert keep_tool(name, "full") is True
        assert keep_tool(name, "standard") is True
        assert keep_tool(name, "minimal") is False
    assert all(keep_tool(name, "agent") for name in RFC39_READ_TOOLS)
    assert not any(keep_tool(name, "agent") for name in RFC39_WRITE_TOOLS)


def test_sym006d_minimal_profile_excludes_new_tools() -> None:
    mcp_server.apply_profile("minimal")
    names = _registered_names()
    assert not (SYM_006D_ADMIN_TOOLS & names)
    assert not (RFC25_CURATOR_CTX_TOOLS & names)
    assert not (CUR016_DEMOTED_TOOLS & names)


def test_sym006d_agent_profile_excludes_new_tools() -> None:
    """RFC 25 §3.2/§3.5: inverted for the curator set — it must be present."""
    mcp_server.apply_profile("agent")
    names = _registered_names()
    assert not (SYM_006D_ADMIN_TOOLS & names)
    assert names >= RFC25_CURATOR_CTX_TOOLS, (
        f"agent profile must expose the curator tools (RFC 25 §3.2/§3.5), "
        f"missing: {sorted(RFC25_CURATOR_CTX_TOOLS - names)}"
    )
    assert not (CUR016_DEMOTED_TOOLS & names), (
        "CUR-016: ctx_docs gave up its agent slot to curator_next — the allowlist stays at 6 names"
    )


def test_sym006d_standard_profile_keeps_new_tools() -> None:
    mcp_server.apply_profile("standard")
    assert (
        _registered_names() >= SYM_006D_ADMIN_TOOLS | RFC25_CURATOR_CTX_TOOLS | CUR016_DEMOTED_TOOLS
    )


def test_cod_doc_mcp_cli_help_defaults_to_agent() -> None:
    """ADO-079: `cod-doc mcp --profile` shares the cod-doc-mcp default."""
    from click.testing import CliRunner

    from cod_doc.cli import main

    result = CliRunner().invoke(main, ["mcp", "--help"])
    assert result.exit_code == 0, result.output
    assert "default: agent" in result.output


def test_cod_doc_mcp_cli_applies_agent_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """ADO-079: `cod-doc mcp --profile agent` filters to the curator allowlist."""
    from click.testing import CliRunner

    from cod_doc.cli import main

    monkeypatch.setattr(mcp_server.mcp, "run", lambda *args, **kwargs: None)
    result = CliRunner().invoke(main, ["mcp", "--profile", "agent"])
    assert result.exit_code == 0, result.output
    assert mcp_server.get_active_profile() == "agent"
    assert _registered_names() == AGENT_TOOLS


def test_cod_doc_mcp_cli_applies_standard_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    from click.testing import CliRunner

    from cod_doc.cli import main

    monkeypatch.setattr(mcp_server.mcp, "run", lambda *args, **kwargs: None)
    result = CliRunner().invoke(main, ["mcp", "--profile", "standard"])
    assert result.exit_code == 0, result.output
    assert mcp_server.get_active_profile() == "standard"
    assert _registered_names() == {n for n in catalog() if keep_tool(n, "standard")}


def test_run_mcp_server_applies_profile_before_serve(monkeypatch: pytest.MonkeyPatch) -> None:
    """Shared entry used by both `cod-doc-mcp` and `cod-doc mcp`."""
    monkeypatch.setattr(mcp_server.mcp, "run", lambda *args, **kwargs: None)
    mcp_server.run_mcp_server(transport="stdio", host="127.0.0.1", port=8001, profile="agent")
    assert mcp_server.get_active_profile() == "agent"
    assert _registered_names() == AGENT_TOOLS


def test_doc_delete_only_on_standard_and_full() -> None:
    """DEBT-006: удаление документа необратимо — его нет в allowlist'ах agent/minimal."""
    assert keep_tool("doc_delete", "full") is True
    assert keep_tool("doc_delete", "standard") is True
    assert keep_tool("doc_delete", "agent") is False
    assert keep_tool("doc_delete", "minimal") is False

    mcp_server.apply_profile("standard")
    assert "doc_delete" in _registered_names()


ASSIST_READ_TOOLS = {"assist_gaps", "assist_get", "assist_list", "assist_policy_get"}


def test_assist_family_per_profile() -> None:
    """RFC 37 §17: agent sees only the four read tools; minimal none; standard/full all."""
    family = {n for n in catalog() if n.startswith("assist_")}
    assert family >= ASSIST_READ_TOOLS
    assert {n for n in family if keep_tool(n, "agent")} == ASSIST_READ_TOOLS
    assert not {n for n in family if keep_tool(n, "minimal")}
    for profile in ("standard", "full"):
        assert all(keep_tool(n, profile) for n in family)


def test_assist_turn_and_manage_tools_not_on_agent_profile() -> None:
    from cod_doc.mcp.access_policy import ASSIST_TURN_TOOLS

    spending = ASSIST_TURN_TOOLS | {"assist_close", "assist_policy_set"}
    assert spending <= catalog()
    assert not any(keep_tool(n, "agent") for n in spending)
    assert all(keep_tool(n, "standard") and keep_tool(n, "full") for n in spending)
