"""ASI-055 (RFC 37 §10, §16): карточка предложения в ленте — применить, отклонить, править.

Решение идёт через ``approval_service.resolve`` под ``identity_scope``: роль, слабая роль и
``stale_base`` — как на MCP/CLI; автор ревизии — владелец веб-сессии.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from cod_doc.api.server import app
from cod_doc.domain.entities import ASSIST_AUTHOR
from cod_doc.infra.models import ActivityEventModel, RevisionModel
from cod_doc.services import approval_service, curator_ops, question_service
from cod_doc.services.assist_service import store
from tests._assist_mcp import assist_demo, open_session, with_db  # noqa: F401
from tests._json import as_json
from tests.api.test_web_assist import _login_as, oidc  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cod_doc.domain.ids import ProjectId

HX = {"HX-Request": "true"}
UPDATE = {"question_id": "Q-001", "context": "Новый контекст."}


@pytest.fixture
def client(assist_demo: None) -> Iterator[TestClient]:  # noqa: F811
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _propose(op: str = "question_update", args: dict[str, Any] | None = None, ref: str = "") -> str:
    """Сессия на предмет (по умолчанию Q-001) и предложение ассистента в её ленте."""
    sid = open_session(ref or f"question:{(args or UPDATE)['question_id']}")
    args = dict(args or UPDATE)

    def make(s: Any, pid: ProjectId) -> str:
        row = store.session_by_id(s, pid, sid)
        assert row is not None
        cop = curator_ops.require(op)
        res = approval_service.request_doc_patch(
            s, pid, op=op, args=args, diff=cop.preview(s, pid, args), rationale="Так понятнее",
            base_revision_id=cop.head(s, pid, args), requested_by=ASSIST_AUTHOR,
            extra={"session_id": sid, "turn_no": 1, "basis": ["E1"], "dropped_blocks": []},
        )  # fmt: skip
        assert res.approval is not None
        aid = res.approval.approval_id
        store.append_message(
            s, row, turn=None, role="agent", kind="proposal", author=ASSIST_AUTHOR,
            body="Так понятнее", payload={"approval_id": aid, "op": op}, now=datetime.now(UTC),
        )  # fmt: skip
        return aid

    return str(with_db(make))


def _approval(aid: str) -> approval_service.Approval:
    a = with_db(lambda s, pid: approval_service.get(s, pid, aid))
    assert a is not None
    return a


def _question(qid: str = "Q-001") -> Any:
    return with_db(lambda s, pid: question_service.get(s, pid, qid))


def _head_author(op: str, args: dict[str, Any]) -> str:
    def read(s: Any, pid: ProjectId) -> str:
        head = curator_ops.require(op).head(s, pid, args)
        return str(
            s.scalars(select(RevisionModel.author).where(RevisionModel.revision_id == head)).one()
        )

    return str(with_db(read))


def _url(aid: str, action: str, sid: str = "AS-001") -> str:
    return f"/p/demo/assist/{sid}/proposals/{aid}/{action}"


@pytest.mark.usefixtures("oidc")
def test_apply_writes_revision_as_session_owner(client: TestClient) -> None:
    aid = _propose()
    _login_as(client, "writer")
    r = client.post(_url(aid, "apply"), headers=HX)
    assert r.status_code == 200, r.text
    assert f'id="assist-prop-{aid}"' in r.text and "l-diff-card-applied" in r.text
    assert "assist:applied" in r.headers.get("HX-Trigger", "")
    a = _approval(aid)
    assert a.status == "approved" and a.resolved_by == "human:alice"
    assert _question().context == UPDATE["context"]
    assert _head_author("question_update", UPDATE) == "human:alice"

    def event(s: Any, _pid: int) -> Any:
        return s.scalars(
            select(ActivityEventModel).where(ActivityEventModel.kind == "approval.resolved")
        ).one()

    ev = with_db(lambda s, pid: (lambda e: (e.scope_id, e.payload))(event(s, pid)))
    assert ev[0] == aid and ev[1]["proposed_by"] == ASSIST_AUTHOR


def test_feed_renders_card_escaped_with_actions(client: TestClient) -> None:
    aid = _propose(args={"question_id": "Q-001", "context": '<img src=x onerror=alert(1)>"'})
    r = client.get("/p/demo/assist/AS-001")
    assert r.status_code == 200, r.text
    assert f'id="assist-prop-{aid}"' in r.text
    assert "<img src=x" not in r.text and "&lt;img src=x onerror=alert(1)&gt;" in r.text
    assert "ревизия будет от human:web" in r.text
    for label in ("Применить", "Отклонить", "Править"):
        assert label in r.text
    assert f'action="{_url(aid, "apply")}"' in r.text


def test_apply_stale_base_shows_expired(client: TestClient) -> None:
    aid = _propose()
    with_db(
        lambda s, pid: question_service.update(
            s, project_id=pid, question_id="Q-001", author="human:bob", context="Человек."
        )
    )
    r = client.post(_url(aid, "apply"), headers=HX)
    assert r.status_code == 200, r.text
    assert "l-diff-card-expired" in r.text and "Перегенерировать" in r.text
    assert "assist:applied" not in r.headers.get("HX-Trigger", "")
    assert _approval(aid).status == "expired"
    assert _question().context == "Человек."


def test_deny_with_reason(client: TestClient) -> None:
    aid = _propose()
    r = client.post(_url(aid, "deny"), data={"reason": "контекст верный"}, headers=HX)
    assert r.status_code == 200, r.text
    assert "l-diff-card-denied" in r.text
    a = _approval(aid)
    assert a.status == "denied" and a.decision_comment == "контекст верный"
    assert _question().context != UPDATE["context"]


@pytest.mark.usefixtures("oidc")
def test_edit_form_and_apply_edited(client: TestClient) -> None:
    aid = _propose()
    _login_as(client, "writer")
    r = client.get(_url(aid, "edit"), headers=HX)
    assert r.status_code == 200, r.text
    assert 'name="context"' in r.text and "Новый контекст." in r.text
    assert 'name="question_id"' not in r.text  # предмет правки не редактируется
    r = client.post(_url(aid, "edit"), data={"context": "Правлено.\r\nВторая строка."}, headers=HX)
    assert r.status_code == 200, r.text
    assert "l-diff-card-applied" in r.text
    a = _approval(aid)
    assert a.status == "approved" and a.decision_comment == "edited"
    assert as_json(a.payload)["applied_args"]["context"] == "Правлено.\nВторая строка."
    assert a.payload["args"] == UPDATE  # исходное предложение не переписано
    assert _question().context == "Правлено.\nВторая строка."
    assert _head_author("question_update", UPDATE) == "human:alice"


@pytest.mark.usefixtures("oidc")
def test_responder_applies_only_question_answer(client: TestClient) -> None:
    answer = _propose("question_answer", {"question_id": "Q-001", "resolution": "Решено так."})
    update = _propose("question_update", {"question_id": "Q-001", "context": "Иначе."})
    _login_as(client, "responder")
    assert client.post(_url(answer, "apply"), headers=HX).status_code == 200
    assert _approval(answer).status == "approved"
    assert client.post(_url(update, "apply"), headers=HX).status_code == 403
    assert _approval(update).status == "pending"
    assert client.post(_url(update, "edit"), data={"context": "x"}, headers=HX).status_code == 403


@pytest.mark.usefixtures("oidc")
def test_reader_on_foreign_question_is_403(client: TestClient) -> None:
    aid = _propose("question_answer", {"question_id": "Q-002", "resolution": "Решено."})
    _login_as(client, "reader")
    r = client.post(_url(aid, "apply"), headers=HX)
    assert r.status_code == 403, r.text
    assert _approval(aid).status == "pending"


def test_foreign_session_proposal_is_404(client: TestClient) -> None:
    aid = _propose()
    other = open_session("question:Q-002")
    for action in ("apply", "deny", "edit"):
        assert client.post(_url(aid, action, other), headers=HX).status_code == 404
    assert client.get(_url(aid, "apply")).status_code == 405  # GET не применяет
    assert _approval(aid).status == "pending"


def test_diff_headers_are_context() -> None:
    from cod_doc.api.web.snippets import diff_lines

    kinds = [line["kind"] for line in diff_lines("--- a\n+++ b\n@@ -1 +1 @@\n-x\n+y\n ctx")]
    assert kinds == ["ctx", "ctx", "ctx", "del", "add", "ctx"]


def test_apply_without_htmx_redirects(client: TestClient) -> None:
    aid = _propose()
    r = client.post(_url(aid, "apply"))
    assert r.status_code == 303
    assert r.headers["location"] == "/p/demo/assist/AS-001"
    assert _approval(aid).status == "approved"
