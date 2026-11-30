"""ASI-028: ``cod-doc ask`` — ход, пробелы, просмотр сессий и политики (RFC 37 §17)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cod_doc.cli import main
from cod_doc.config import Config
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import question_service
from cod_doc.services.assist_service import (
    AssistAccessError,
    AssistBudgetError,
    AssistBusyError,
    AssistDisabledError,
    AssistLLMUnavailableError,
)
from tests._scripted_adapter import ScriptedAdapter, json_action, scripted_registered

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

READY = {"action": "ready"}
READ = {"action": "read", "calls": [{"tool": "question_get", "args": {"question_id": "Q-001"}}]}
ANSWER = {"action": "answer", "blocks": [{"text": "Решено [E1].", "cites": ["E1"]}]}
UNCONFIRMED = {"action": "answer", "blocks": [{"text": "Просто мнение.", "cites": []}]}
ASK = {
    "action": "ask",
    "ask": "Какой вариант?",
    "why": "От него зависит ответ",
    "options": ["Первый", "Второй", "Третий"],
}


def script(*steps: dict[str, Any]) -> ScriptedAdapter:
    return ScriptedAdapter([json_action(s) for s in steps])


@pytest.fixture
def demo(tmp_path: Path) -> Iterator[None]:
    root = tmp_path / "demo"
    root.mkdir()
    runner = CliRunner()
    res = runner.invoke(main, ["project", "add", str(root), "--name", "demo"])
    assert res.exit_code == 0, res.output
    cfg = Config.load()  # config.yaml хранит полный дамп: env COD_DOC_* его не перебьёт
    cfg.llm_adapter, cfg.model, cfg.lite_model = "scripted", "main-m", "lite-m"
    cfg.save()
    entry = cfg.get_project("demo")
    assert entry is not None
    factory, engine = db_for_entry(entry)
    with transactional(factory) as s:
        project = ProjectRepository(s).get_by_slug("demo")
        assert project is not None and project.row_id is not None
        question_service.create(
            s, project_id=project.row_id, title="Q-001", question="?", author="human:alice",
            question_id="Q-001", owner="alice",
        )  # fmt: skip
    engine.dispose()
    yield


def ask(*args: str, adapter: ScriptedAdapter | None = None) -> Any:
    with scripted_registered(adapter or script()):
        return CliRunner().invoke(main, ["ask", *args])


def test_turn_prints_answer_with_cites(demo: None) -> None:
    res = ask("turn", "question:Q-001", "что решено?", "-p", "demo", adapter=script(READY, ANSWER))
    assert res.exit_code == 0, res.output
    assert "Решено [E1]." in res.output
    assert "Источники:" in res.output
    assert any(
        line.strip().startswith("E1 question:Q-001 rev=") for line in res.output.splitlines()
    ), res.output
    assert "AS-001" in res.output


def test_shortcut_without_turn_subcommand(demo: None) -> None:
    res = ask("question:Q-001", "что решено?", "-p", "demo", adapter=script(READY, ANSWER))
    assert res.exit_code == 0, res.output
    assert "Решено [E1]." in res.output
    gaps = ask("gaps", "question:Q-001", "-p", "demo")  # не перехватывается сокращением
    assert gaps.exit_code == 0, gaps.output
    assert "Решено" not in gaps.output


def test_json_output_is_parseable(demo: None) -> None:
    res = ask(
        "turn", "question:Q-001", "что решено?", "-p", "demo", "--json",
        adapter=script(READY, ANSWER),
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert {
        "session_id", "turn_no", "mode", "stopped", "messages", "proposals", "tokens_in",
        "tokens_out", "budget_left",
    } <= data.keys()  # fmt: skip
    assert (data["session_id"], data["stopped"]) == ("AS-001", "answered")


def test_clarify_is_rendered_with_numbered_options(demo: None) -> None:
    res = ask("turn", "question:Q-001", "что решено?", "-p", "demo", adapter=script(ASK))
    assert res.exit_code == 0, res.output
    assert "Какой вариант?" in res.output
    assert "1. Первый" in res.output and "3. Третий" in res.output
    assert "cod-doc ask turn --session AS-001 --reply-to " in res.output
    assert "--option N" in res.output


def test_unconfirmed_block_is_marked(demo: None) -> None:
    res = ask("turn", "question:Q-001", "мнение?", "-p", "demo", adapter=script(READY, UNCONFIRMED))
    assert res.exit_code == 0, res.output
    assert "[не подтверждено] Просто мнение." in res.output


@pytest.mark.parametrize(
    ("exc", "code", "needle"),
    [
        (AssistBusyError(3, "human:bob"), 2, "идёт ход участника human:bob"),
        (AssistBudgetError("project", datetime(2026, 12, 1, tzinfo=UTC)), 3, "2026-12-01"),
        (AssistAccessError("writer"), 4, "writer"),
        (AssistDisabledError(), 4, ""),
        (AssistLLMUnavailableError("LLM не настроен"), 5, "LLM не настроен"),
    ],
)
def test_errors_map_to_exit_codes(
    demo: None, monkeypatch: pytest.MonkeyPatch, exc: Exception, code: int, needle: str
) -> None:
    async def boom(*_a: object, **_k: object) -> None:
        raise exc

    monkeypatch.setattr("cod_doc.services.assist_service.turn", boom)
    res = ask("turn", "question:Q-001", "x", "-p", "demo")
    assert res.exit_code == code, res.output
    assert needle in res.output
    as_json = ask("turn", "question:Q-001", "x", "-p", "demo", "--json")
    assert as_json.exit_code == code
    payload = json.loads(as_json.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == exc.code  # type: ignore[attr-defined]
    assert needle in payload["error"]["message"]


def test_gaps_show_list_policy(demo: None) -> None:
    done = ask("turn", "question:Q-001", "что?", "-p", "demo", adapter=script(READ, READY, ANSWER))
    assert done.exit_code == 0, done.output

    gaps = ask("gaps", "question:Q-001", "-p", "demo", "--json")
    assert gaps.exit_code == 0, gaps.output
    card = json.loads(gaps.stdout)
    assert card["target"] == {"kind": "question", "ref": "Q-001"}
    assert ask("gaps", "question:Q-001", "-p", "demo").exit_code == 0

    show = ask("show", "AS-001", "-p", "demo")
    assert show.exit_code == 0, show.output
    assert "Решено [E1]." in show.output
    view = json.loads(ask("show", "AS-001", "-p", "demo", "--json").stdout)
    assert view["session"]["session_id"] == "AS-001"
    after = json.loads(ask("show", "AS-001", "-p", "demo", "--after", "999", "--json").stdout)
    assert after["messages"] == []
    steps = json.loads(ask("show", "AS-001", "-p", "demo", "--steps", "--json").stdout)
    assert len(steps["messages"]) > len(view["messages"])

    listed = ask("list", "--target", "question:Q-001", "-p", "demo", "--json")
    assert [x["session_id"] for x in json.loads(listed.stdout)["sessions"]] == ["AS-001"]
    assert "AS-001" in ask("list", "-p", "demo", "--status", "open").output
    closed = json.loads(ask("list", "-p", "demo", "--status", "closed", "--json").stdout)
    assert closed == {"sessions": []}

    pol = ask("policy", "show", "-p", "demo", "--json")
    assert pol.exit_code == 0, pol.output
    data = json.loads(pol.stdout)
    assert data["effective_level"] == "read"
    assert data["limits"]["tokens_per_turn"] > 0
    assert "уровень: read" in ask("policy", "show", "-p", "demo").output
