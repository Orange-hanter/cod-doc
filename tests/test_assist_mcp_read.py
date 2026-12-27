"""ASI-030: MCP-тулы чтения ассистента — assist_gaps/get/list/policy_get (RFC 37 §17)."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING

import pytest

from cod_doc.config import Config
from cod_doc.services import request_identity
from cod_doc.services.assist_service import AssistAccessLevel, policy
from cod_doc.services.request_identity import AccessDeniedError, Identity
from tests._assist_mcp import (  # noqa: F401
    LOCAL,
    assist_demo,
    open_session,
    project_uid,
    tool,
    with_db,
)
from tests._json import as_json

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.usefixtures("assist_demo")


def test_assist_get_returns_thread() -> None:
    sid = open_session()
    out = tool("assist_get")(project="demo", session_id=sid)
    assert out["session"]["session_id"] == sid
    assert isinstance(out["messages"], list)
    assert isinstance(out["context"], list)
    assert out["active_turn"] is None


def test_assist_gaps_list_policy() -> None:
    sid = open_session()
    gaps = tool("assist_gaps")(project="demo", target_kind="question", target_ref="Q-001")
    assert gaps["lens"] == "question"
    assert isinstance(gaps["gaps"], list)
    assert all({"rule", "text", "ref", "severity"} <= g.keys() for g in gaps["gaps"])

    listed = tool("assist_list")(project="demo", target_kind="question", target_ref="Q-001")
    assert [s["session_id"] for s in listed["sessions"]] == [sid]
    assert tool("assist_list")(project="demo", status="closed")["sessions"] == []

    pol = tool("assist_policy_get")(project="demo")
    assert pol["access_level"] == "read"
    assert pol["effective_level"] == "read"
    assert {"tokens_per_turn", "tokens_per_day", "tokens_per_member_day"} <= pol["limits"].keys()


def test_project_is_required() -> None:
    with pytest.raises(ValueError, match="project"):
        tool("assist_policy_get")(project=None)


@contextlib.contextmanager
def as_reader(uid: str, tools: set[str]) -> Iterator[None]:
    ident = Identity(
        actor_uid="uid-1", handle="alice", kind="human", token_label="t",
        authors={"alice": "human"}, roles={uid: "reader"},
    )  # fmt: skip
    with request_identity.bind(ident):
        request_identity.set_tools(frozenset(tools))
        yield


def test_reader_can_read_under_token() -> None:
    sid = open_session()
    with as_reader(project_uid(), {"assist_get"}):
        out = tool("assist_get")(project="demo", session_id=sid)
    assert out["session"]["session_id"] == sid
    with as_reader("other-uid", {"assist_get"}), pytest.raises(AccessDeniedError):
        tool("assist_get")(project="demo", session_id=sid)


def test_disabled_level_returns_error_envelope() -> None:
    sid = open_session()
    cfg = Config.load()
    with_db(
        lambda s, pid: policy.policy_set(
            s, pid, caller=LOCAL, access_level=AssistAccessLevel.OFF, cfg=cfg
        )
    )
    for name, args in (
        ("assist_get", {"session_id": sid}),
        ("assist_gaps", {"target_kind": "question", "target_ref": "Q-001"}),
        ("assist_list", {}),
    ):
        out = tool(name)(project="demo", **args)
        assert out["ok"] is False
        assert out["error"]["code"] == "assist_disabled"
    assert tool("assist_policy_get")(project="demo")["effective_level"] == "off"


@pytest.mark.parametrize(
    ("name", "args"),
    [
        ("assist_get", {"session_id": "as-nope"}),
        ("assist_context_set", {"session_id": "as-nope"}),
        ("assist_turn_cancel", {"session_id": "as-nope"}),
        ("assist_gaps", {"target_kind": "task", "target_ref": "ZZZ-999"}),
        ("assist_open", {"target_kind": "task", "target_ref": "ZZZ-999", "author": "human:t"}),
    ],
)
async def test_error_envelope_survives_output_validation(name: str, args: dict[str, str]) -> None:
    """Через FastMCP, а не функцией: конверт не проходил проверку по ``TypedDict`` успеха."""
    from cod_doc.mcp.server import mcp

    _, structured = as_json(await mcp.call_tool(name, {"project": "demo", **args}))
    assert structured["ok"] is False
    assert structured["error"]["code"]
