"""Общие помощники тестов ``cod-doc ask`` (ASI-028, ASI-029)."""

from __future__ import annotations

from typing import Any

from click.testing import CliRunner

from cod_doc.cli import main
from tests._scripted_adapter import ScriptedAdapter, json_action, scripted_registered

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


def ask(*args: str, adapter: ScriptedAdapter | None = None, input: str | None = None) -> Any:
    with scripted_registered(adapter or script()):
        return CliRunner().invoke(main, ["ask", *args], input=input)
