"""DEBT-036: ``cod-doc serve`` на свежем конфиге не запускает встроенного агента."""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi.testclient import TestClient

from cod_doc.config import Config, ProjectEntry
from cod_doc.mcp.server import mcp

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _started(monkeypatch: pytest.MonkeyPatch, cfg: Config) -> bool:
    import cod_doc.agent.orchestrator as orchestrator
    from cod_doc.api.server import app

    calls: list[Config] = []

    async def run_daemon(config: Config, log_callback: object = None) -> None:
        calls.append(config)

    monkeypatch.setattr(orchestrator, "run_daemon", run_daemon)
    cfg.save()
    with TestClient(app) as client:
        client.get("/api/health")
    return bool(calls)


def test_serve_with_an_api_key_starts_no_agent(
    isolated_cod_doc_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not _started(monkeypatch, Config(api_key="sk-test"))


def test_agent_starts_when_switched_on(
    isolated_cod_doc_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _started(monkeypatch, Config(api_key="sk-test", agent_enabled=True))


def test_project_joins_the_agent_cycle_only_explicitly(tmp_path: Path) -> None:
    assert not ProjectEntry(name="p", path=str(tmp_path)).daemon_enabled


async def test_approval_hint_does_not_send_to_the_built_in_agent() -> None:
    """Агент запускает только задачи из YAML — продолжить задачу из БД он не может."""
    tools = {tool.name: tool.description or "" for tool in await mcp.list_tools()}
    assert "wake_hint" in tools["approval_resolve"]
    assert "run_agent_once" not in tools["approval_resolve"]
