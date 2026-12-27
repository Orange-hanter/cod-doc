"""ASI-029: ``cod-doc ask`` — open, cancel, close, context, policy set и REPL (RFC 37 §17)."""

from __future__ import annotations

import asyncio
import getpass
import json
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from cod_doc.config import Config
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.infra.models import ActivityEventModel, AssistPolicyModel, AssistTurnModel
from tests._ask_cli import ANSWER, ASK, READY, ask, script
from tests._scripted_adapter import ScriptedAdapter, raise_status, text

if TYPE_CHECKING:
    import pytest

    from cod_doc.domain.ids import ProjectId


def _json(*args: str, adapter: ScriptedAdapter | None = None) -> Any:
    res = ask(*args, "-p", "demo", "--json", adapter=adapter)
    assert res.exit_code == 0, res.output
    return json.loads(res.stdout)


def test_open_prints_session_id(demo: None) -> None:
    assert _json("open", "question:Q-001") == {"session_id": "AS-001", "created": True}
    assert _json("open", "question:Q-001") == {"session_id": "AS-001", "created": False}
    assert "AS-001" in ask("open", "question:Q-001", "-p", "demo").output


def test_cancel_and_close(demo: None) -> None:
    _json("open", "question:Q-001")
    res = ask("cancel", "AS-001", "-p", "demo")
    assert res.exit_code == 1
    assert "активного хода нет" in res.output

    # без итога модели: адаптер не вызывается (пустой сценарий упал бы)
    closed = _json("close", "AS-001", "--no-summarize")
    assert closed["status"] == "closed"
    assert "Ходов: 0" in closed["summary"]

    ask("question:Q-002", "что?", "-p", "demo", adapter=script(READY, ANSWER))
    adapter = ScriptedAdapter([text("Итог от модели")])
    closed = _json("close", "AS-002", adapter=adapter)
    assert closed["summary"] == "Итог от модели"
    assert [c["model"] for c in adapter.calls] == ["lite-m"]


def test_context_add_remove(demo: None) -> None:
    _json("open", "question:Q-001")
    added = _json("context", "AS-001", "--add", "question:Q-002")
    assert "question:Q-002" in {c["ref"] for c in added["context"]}
    removed = _json("context", "AS-001", "--remove", "question:Q-002")
    assert "question:Q-002" not in {c["ref"] for c in removed["context"]}
    assert ask("context", "AS-001", "--remove", "question:Q-002", "-p", "demo").exit_code == 1


def _policy() -> tuple[tuple[str, int | None], list[str | None]]:
    """(уровень, суточный лимит проекта) и авторы событий ``assist.policy_changed``."""
    entry = Config.load().get_project("demo")
    assert entry is not None
    factory, engine = db_for_entry(entry)
    with transactional(factory, commit=False) as s:
        row = s.scalars(select(AssistPolicyModel)).one()
        actors = list(
            s.scalars(
                select(ActivityEventModel.actor_id).where(
                    ActivityEventModel.kind == "assist.policy_changed"
                )
            )
        )
        state = (row.access_level, row.tokens_per_day)
    engine.dispose()
    return state, actors


def test_policy_set_emits_event(demo: None) -> None:
    res = ask("policy", "set", "--level", "draft", "--tokens-per-day", "200000", "-p", "demo")
    assert res.exit_code == 0, res.output
    state, actors = _policy()
    assert state == ("draft", 200000)
    assert actors == [f"human:{getpass.getuser()}"]

    res = ask("policy", "set", "--tokens-per-day", "default", "-p", "demo")
    assert res.exit_code == 0, res.output
    assert _policy()[0] == ("draft", None)
    assert ask("policy", "set", "--tokens-per-day", "abc", "-p", "demo").exit_code == 2


def test_repl_turn_then_clarify_choice(demo: None) -> None:
    res = ask(
        "turn", "question:Q-001", "-p", "demo", adapter=script(ASK, READY, ANSWER),
        input="что решено?\n2\n/quit\n",
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    assert "Какой вариант?" in res.output and "Решено [E1]." in res.output
    view = _json("show", "AS-001")
    (reply,) = [
        m for m in view["messages"] if isinstance(m["payload"], dict) and m["payload"].get("option")
    ]
    assert reply["payload"]["option"] == 2
    assert isinstance(reply["payload"]["reply_to"], int)
    assert reply["body"] == "Второй"


def test_repl_commands(demo: None) -> None:
    adapter = ScriptedAdapter([*script(READY, ANSWER)._steps, text("Итог REPL")])
    res = ask(
        "turn", "question:Q-001", "-p", "demo", adapter=adapter,
        input="/mode check\n/gaps\n\nпроверь\n/close\n",
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    assert "check" in res.output
    assert "Решено [E1]." in res.output or "[не подтверждено]" in res.output
    view = _json("show", "AS-001")
    assert view["session"]["status"] == "closed"
    assert view["session"][
        "summary"
    ]  # итог собран без падения (сценарий исчерпан → детерминированный)

    eof = ask("turn", "question:Q-001", "-p", "demo", input="")
    assert eof.exit_code == 0, eof.output
    assert "Traceback" not in eof.output


def test_repl_ctrl_c_cancels_and_continues(demo: None, monkeypatch: pytest.MonkeyPatch) -> None:
    async def interrupted(*_a: object, **_k: object) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr("cod_doc.services.assist_service.turn", interrupted)
    res = ask("turn", "question:Q-001", "-p", "demo", input="вопрос\n/quit\n")
    assert res.exit_code == 0, res.output
    assert "ход отменён" in res.output


def test_ctrl_c_finishes_turn_so_next_turn_works(
    demo: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cod_doc.services import assist_service

    start = assist_service.turn_start

    async def interrupted(factory: Any, project_id: ProjectId, **kw: Any) -> None:
        with transactional(factory) as s:  # ход поставлен, исполнитель умирает
            start(
                s, project_id, text=kw["text"], mode=kw["mode"], caller=kw["caller"],
                target=kw["target"], cfg=kw["cfg"],
            )  # fmt: skip
        raise KeyboardInterrupt

    with monkeypatch.context() as m:
        m.setattr("cod_doc.services.assist_service.turn", interrupted)
        res = ask("turn", "question:Q-001", "x", "-p", "demo")
    assert res.exit_code == 130, res.output

    entry = Config.load().get_project("demo")
    assert entry is not None
    factory, engine = db_for_entry(entry)
    with transactional(factory, commit=False) as s:
        turn = s.scalars(select(AssistTurnModel)).one()
        assert (turn.status, turn.stopped) == ("done", "cancelled")
        events = [e.kind for e in s.scalars(select(ActivityEventModel))]
    engine.dispose()
    assert "assist.turn" in events

    again = ask("turn", "--session", "AS-001", "ещё", "-p", "demo", adapter=script(READY, ANSWER))
    assert again.exit_code == 0, again.output
    assert "Решено [E1]." in again.output


def test_stopped_error_exits_nonzero_and_json_keeps_result(demo: None) -> None:
    res = ask(
        "turn", "question:Q-001", "x", "-p", "demo", "--json",
        adapter=ScriptedAdapter([raise_status(500)]),
    )  # fmt: skip
    assert res.exit_code == 6, res.output
    assert json.loads(res.stdout)["stopped"] == "error"
