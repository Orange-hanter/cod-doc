"""Smoke tests for the native COD-DOC MCP server."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")
from mcp import StdioServerParameters
from mcp.client.session import ClientSession
from mcp.client.stdio import stdio_client

from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project


@pytest.fixture
def mcp_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[ProjectEntry, Path]:
    config_dir = tmp_path / ".cod-doc-home"
    # ADO-068: путь резолвится в момент вызова — достаточно COD_DOC_HOME.
    config_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("COD_DOC_HOME", str(config_dir))

    repo = tmp_path / "mcp-repo"
    repo.mkdir()
    entry = ProjectEntry(name="mcp-test", path=str(repo))
    Project(entry).init()
    cfg = Config(api_key="sk-test", model="test/model", base_url="https://example.com")
    cfg.projects = [entry.model_dump()]
    cfg.save()
    return entry, config_dir


def _open_stdio_client(config_dir: Path):
    params = StdioServerParameters(
        command=sys.executable,  # ADO-070: не хардкодить .venv — в CI его нет
        # Tests assert presence of the kept legacy agent tools (run_agent_once,
        # …) which are hidden under the cycle-4 'standard' default. Pin
        # --profile full for back-compat coverage.
        args=["-m", "cod_doc.mcp.server", "--transport", "stdio", "--profile", "full"],
        env={**os.environ, "COD_DOC_HOME": str(config_dir)},
        cwd=str(Path(__file__).resolve().parents[1]),
    )
    return stdio_client(params)


@pytest.mark.anyio
async def test_mcp_lists_tools(mcp_project: tuple[ProjectEntry, Path]) -> None:
    _, config_dir = mcp_project
    async with (
        _open_stdio_client(config_dir) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()

    tool_names = [tool.name for tool in tools.tools]
    # legacy agent tools kept after STB-002 (YAML CRUD removed)
    assert "run_agent_once" in tool_names
    # COD-032: DB-backed tool groups
    assert "task_list" in tool_names
    assert "task_create" in tool_names
    assert "task_complete" in tool_names
    # ADO-025: dependency-edge removal surface
    assert "task_remove_dependency" in tool_names
    # ADO-202: dependency-edge upsert surface
    assert "task_add_dependency" in tool_names
    assert "doc_list" in tool_names
    assert "doc_get" in tool_names
    assert "doc_section_get" in tool_names
    assert "doc_export" in tool_names
    # ADO-022: the only way an agent can get past the fidelity guard
    assert "doc_backfill_projection" in tool_names
    assert "doc_restore_titles" in tool_names
    assert "plan_list" in tool_names
    assert "plan_progress" in tool_names
    assert "plan_ready" in tool_names
    assert "plan_critical_path" in tool_names
    # PCA-901: plan-create surface
    assert "plan_create" in tool_names
    assert "plan_section_create" in tool_names
    # ADO-203: section edit/move/delete surface
    assert "plan_section_update" in tool_names
    assert "plan_section_move" in tool_names
    assert "plan_section_delete" in tool_names
    # PCA-010: heartbeat-context surface
    assert "task_heartbeat_context" in tool_names
    # PCA-032: run-id audit trail
    assert "run_get" in tool_names
    # ASI-030: assistant read tools
    for name in ("assist_gaps", "assist_get", "assist_list", "assist_policy_get"):
        assert name in tool_names
    # ADR-012 (ADO-044): run_list / run_revert / activity_for_run удалены —
    # run_id пуст на всех мутациях, кроме встроенного раннера.
    assert "run_list" not in tool_names
    assert "run_revert" not in tool_names
    assert "activity_for_run" not in tool_names
    # PCA-033: run-revert dry-run
    # PCA-003: agent-skill catalog
    assert "skill_list" in tool_names
    assert "skill_get" in tool_names
    assert "story_list" in tool_names
    assert "story_create" in tool_names
    assert "story_coverage" in tool_names
    assert "link_list" in tool_names
    assert "link_verify" in tool_names
    assert "revision_list" in tool_names
    assert "revision_revert" in tool_names
    # ADO-228 (RFC 27 F9, N7): server-side revision aggregate
    assert "revision_summary" in tool_names
    # AFT-008 (RFC 27 F9): activity feed aggregates + actor_id filter
    assert "activity_summary" in tool_names
    # SYM-006D / RFC 22: findings + ctx aliases (standard/full profiles)
    assert "finding_list" in tool_names
    assert "finding_get" in tool_names
    assert "finding_promote" in tool_names
    assert "finding_dismiss" in tool_names
    assert "ctx_docs" in tool_names
    assert "ctx_search" in tool_names
    assert "ctx_drift" in tool_names
    assert "ctx_drift_gate" in tool_names
    # RFC 25 §3.5 / CUR-016: doc card куратора (профиль agent + standard/full)
    assert "curator_next" in tool_names


# STB-002 (2026-06-08): removed test_mcp_add_task_and_get_master — it exercised
# the legacy YAML add_task + get_master tools, both deleted now that the DB is
# the source of truth. DB-backed task creation is covered by
# tests/test_mcp_task_create_field_passthrough.py and
# tests/integration/test_agent_profile_mcp.py.
