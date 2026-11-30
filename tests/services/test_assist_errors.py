"""ASI-012: иерархия ошибок ассистента — листья с полями, модуль только на stdlib."""

from __future__ import annotations

import ast
import sys
from datetime import UTC, datetime
from pathlib import Path

from cod_doc.services.assist_service import errors as err


def test_errors_are_leaf_and_carry_fields() -> None:
    busy = err.AssistBusyError(turn_no=3, requested_by="human:a")
    assert (busy.turn_no, busy.requested_by) == (3, "human:a")
    reset = datetime(2026, 12, 3, tzinfo=UTC)
    budget = err.AssistBudgetError(scope="member", resets_at=reset)
    assert (budget.scope, budget.resets_at) == ("member", reset)
    assert err.AssistAccessError(required="writer").required == "writer"
    assert err.AssistTargetError(kind="adr", ref="ADR-1").ref == "ADR-1"
    assert err.AssistPrivacyError(ref="a.md", reason="restricted").reason == "restricted"
    assert err.AssistSessionClosedError("AS-001").session_id == "AS-001"
    assert err.AssistProtocolError("bad").detail == "bad"

    leaves = [
        c
        for c in vars(err).values()
        if isinstance(c, type) and issubclass(c, err.AssistError) and c is not err.AssistError
    ]
    assert len(leaves) == 9
    assert len({c.code for c in leaves}) == len(leaves)
    for c in leaves:
        assert c.__bases__ == (err.AssistError,), c


def test_errors_module_imports_only_stdlib() -> None:
    tree = ast.parse(Path(err.__file__).read_text(encoding="utf-8"))
    roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            roots |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            roots.add((node.module or "").split(".")[0])
    assert roots <= set(sys.stdlib_module_names)
