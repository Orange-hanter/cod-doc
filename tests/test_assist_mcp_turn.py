"""ASI-031: MCP-тулы хода и управления ассистента (RFC 37 §17, §15.2)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.infra.models import ActivityEventModel
from cod_doc.mcp.access_policy import ASSIST_TURN_TOOLS, QUESTION_ANSWER_TOOLS, READER_TOOLS
from cod_doc.services import request_identity
from cod_doc.services.assist_service import background
from cod_doc.services.request_identity import AccessDeniedError, Identity
from tests._ask_cli import ANSWER, ASK, READY, script
from tests._assist_mcp import (  # noqa: F401
    assist_demo,
    open_session,
    project_uid,
    tool,
    with_db,
)
from tests._scripted_adapter import scripted_registered

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.usefixtures("assist_demo")

ALICE = "agent:test"


async def _turn(**kw: Any) -> Any:
    args = {"project": "demo", "author": ALICE, "text": "что решено?"} | kw
    return await tool("assist_turn")(**args)


async def test_assist_turn_wait_true_returns_result() -> None:
    with scripted_registered(script(READY, ANSWER)):
        out = await _turn(mode="discuss", target_kind="question", target_ref="Q-001")
    assert (out["session_id"], out["turn_no"], out["stopped"]) == ("AS-001", 1, "answered")
    assert out["messages"]


async def test_assist_turn_wait_false_returns_ticket() -> None:
    with scripted_registered(script(READY, ANSWER)):
        out = await _turn(target_kind="question", target_ref="Q-001", wait=False)
        assert {"session_id", "turn_id", "turn_no", "user_seq"} <= out.keys()
        assert "stopped" not in out
        for _ in range(500):
            if not background.active():
                break
            await asyncio.sleep(0.01)
    view = tool("assist_get")(project="demo", session_id=out["session_id"])
    assert view["active_turn"] is None
    assert any(m["role"] == "agent" and m["kind"] == "text" for m in view["messages"])


async def test_reply_to_clarify_via_mcp() -> None:
    with scripted_registered(script(ASK)):
        first = await _turn(target_kind="question", target_ref="Q-001")
    assert first["stopped"] == "clarify"
    seq = next(m["seq"] for m in first["messages"] if m["kind"] == "clarify")
    with scripted_registered(script(READY, ANSWER)):
        second = await _turn(session_id=first["session_id"], text="", reply_to=seq, option=1)
    assert (second["session_id"], second["turn_no"], second["stopped"]) == ("AS-001", 2, "answered")


def _identity(role: str, handle: str = "alice") -> Identity:
    return Identity(
        actor_uid="uid-1", handle=handle, kind="human", token_label="t",
        authors={handle: "human"}, roles={project_uid(): role},
    )  # fmt: skip


@contextlib.contextmanager
def _bound(role: str, tools: set[str], handle: str = "alice") -> Iterator[None]:
    with request_identity.bind(_identity(role, handle)):
        request_identity.set_tools(frozenset(tools))
        yield


async def test_reader_reads_but_cannot_turn_on_foreign_question() -> None:
    sid = open_session("question:Q-002")
    with _bound("reader", {"assist_get"}):
        assert tool("assist_get")(project="demo", session_id=sid)["session"]["session_id"] == sid
    with _bound("reader", {"assist_turn"}), scripted_registered(script()):
        out = await _turn(author="human:alice", target_kind="question", target_ref="Q-002")
    assert out["ok"] is False
    assert out["error"]["code"] == "assist_access"

    with _bound("reader", {"assist_turn"}), scripted_registered(script(READY, ANSWER)):
        own = await _turn(author="human:alice", target_kind="question", target_ref="Q-001")
    assert own["stopped"] == "answered"
    actors = with_db(
        lambda s, _pid: list(
            s.scalars(
                select(ActivityEventModel.actor_id).where(ActivityEventModel.kind == "assist.turn")
            )
        )
    )
    assert actors == ["agent:assist"]


async def test_reader_cannot_call_non_turn_assist_writes() -> None:
    sid = open_session()
    with _bound("reader", {"assist_close"}), pytest.raises(AccessDeniedError):
        await tool("assist_close")(project="demo", session_id=sid, author="human:alice")
    with _bound("reader", {"assist_policy_set"}), pytest.raises(AccessDeniedError):
        tool("assist_policy_set")(project="demo", access_level="off", author="human:alice")


async def test_author_must_belong_to_token() -> None:
    with _bound("writer", {"assist_turn"}), pytest.raises(AccessDeniedError):
        await _turn(author="human:bob", target_kind="question", target_ref="Q-001")


def test_author_has_no_default_on_spending_tools() -> None:
    import inspect

    for name in ("assist_open", "assist_turn", "assist_close"):
        param = inspect.signature(tool(name)).parameters["author"]
        assert param.default is inspect.Parameter.empty, name


async def test_manage_tools_roundtrip() -> None:
    opened = tool("assist_open")(
        project="demo", target_kind="question", target_ref="Q-001", author="human:alice"
    )
    assert opened == {"session_id": "AS-001", "created": True}
    sid = opened["session_id"]

    ctx = tool("assist_context_set")(
        project="demo", session_id=sid, add=["question:Q-002"], author="human:alice"
    )
    assert "question:Q-002" in {c["ref"] for c in ctx["context"]}
    none = tool("assist_turn_cancel")(project="demo", session_id=sid, author="human:alice")
    assert none["cancelled"] is False

    pol = tool("assist_policy_set")(
        project="demo", access_level="draft", tokens_per_day=5000, author="human:alice"
    )
    assert (pol["access_level"], pol["tokens_per_day"]) == ("draft", 5000)
    pol = tool("assist_policy_set")(project="demo", tokens_per_day="default", author="human:alice")
    assert pol["tokens_per_day"] is None

    closed = await tool("assist_close")(
        project="demo", session_id=sid, summarize=False, author="human:alice"
    )
    assert closed["status"] == "closed"


def test_turn_tools_are_live_and_not_in_reader_list() -> None:
    assert {
        "assist_open",
        "assist_turn",
        "assist_turn_cancel",
        "assist_context_set",
    } == ASSIST_TURN_TOOLS
    assert not ASSIST_TURN_TOOLS & READER_TOOLS
    assert not ASSIST_TURN_TOOLS & QUESTION_ANSWER_TOOLS
