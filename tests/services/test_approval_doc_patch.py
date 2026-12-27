"""ACU-008: approval `doc_patch` — payload, отпечаток, память отказа."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel, ProjectModel
from cod_doc.services import approval_service, doc_service
from cod_doc.services.curator_ops import CURATOR_OPS, CuratorOpError
from tests._json import as_json
from tests.services.test_curator_ops_contract import _BODY, CONTRACT_CASES, _patch
from tests.services.test_curator_ops_contract import _propose as _contract_propose

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

_ARGS: dict[str, Any] = {"doc_key": "guide", "anchor": "setup", "old": "a.md", "new": "b.md"}


def _project(session: Session) -> ProjectId:
    now = datetime.now(UTC)
    project = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
    project.created = now
    project.updated = now
    session.add(project)
    session.flush()
    return project.row_id


def _propose(
    session: Session, pid: ProjectId, *, args: dict[str, Any] = _ARGS, now: datetime | None = None
) -> approval_service.DocPatchRequest:
    return approval_service.request_doc_patch(
        session,
        pid,
        op="link_retarget",
        args=args,
        diff="-[x](a.md)\n+[x](b.md)\n",
        rationale="a.md переехал в b.md",
        base_revision_id="rev-1",
        now=now,
    )


def test_a_new_proposal_carries_the_full_payload(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        result = _propose(session, pid)

    assert result.outcome == "created"
    assert result.approval is not None
    assert result.approval.approval_type == approval_service.DOC_PATCH
    assert result.approval.requested_by == "agent:curator"
    payload = as_json(result.approval.payload)
    assert payload["op"] == "link_retarget"
    assert payload["args"] == _ARGS
    assert payload["base_revision_id"] == "rev-1"
    assert payload["fingerprint"] == result.fingerprint
    assert payload["diff"].startswith("-[x]")


def test_a_pending_duplicate_is_not_created_again(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        first = _propose(session, pid)
        # Тот же смысл, другой порядок ключей и другая формулировка — тот же отпечаток.
        again = approval_service.request_doc_patch(
            session,
            pid,
            op="link_retarget",
            args=dict(reversed(list(_ARGS.items()))),
            diff="другой diff\n",
            rationale="другие слова",
        )
        pending = approval_service.list_approvals(session, pid, status="pending")

    assert again.outcome == "duplicate"
    assert again.approval is not None and first.approval is not None
    assert again.approval.approval_id == first.approval.approval_id
    assert pending["total"] == 1


def test_a_denied_proposal_stays_quiet_for_30_days_then_returns(
    engine_with_schema: Engine,
) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        first = _propose(session, pid)
        assert first.approval is not None
        approval_service.resolve(
            session, pid, first.approval.approval_id, decision="deny", resolved_by="human:dakh"
        )

        soon = _propose(session, pid, now=datetime.now(UTC) + timedelta(days=29))
        later = _propose(
            session,
            pid,
            now=datetime.now(UTC) + timedelta(days=approval_service.DENIAL_MEMORY_DAYS + 1),
        )

    assert soon.outcome == "suppressed"
    assert soon.approval is None
    assert later.outcome == "created"


def test_different_args_are_a_different_proposal(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        _propose(session, pid)
        other = _propose(session, pid, args={**_ARGS, "new": "c.md"})

    assert other.outcome == "created"


def test_an_empty_diff_is_refused(engine_with_schema: Engine) -> None:
    with (
        transactional(make_session_factory(engine_with_schema)) as session,
        pytest.raises(ValueError, match="diff"),
    ):
        approval_service.request_doc_patch(
            session, _project(session), op="link_retarget", args=_ARGS, diff=" ", rationale="r"
        )


# --------------------------------------------------------------------- #
# ASI-038: extra, edited_args, происхождение, TTL, count_pending         #
# --------------------------------------------------------------------- #

_PATCH = CONTRACT_CASES["section_patch"]


def _setup_body(session: Session, pid: ProjectId) -> str:
    doc = doc_service.get(session, pid, "guide")
    assert doc is not None and doc.row_id is not None
    return next(
        s.body
        for s in doc_service.get_sections(session, doc.row_id, project_id=pid)
        if s.anchor == "setup"
    )


def _status(session: Session, pid: ProjectId, approval_id: str) -> str:
    approval = approval_service.get(session, pid, approval_id)
    assert approval is not None
    return approval.status


def _approve_edited(
    session: Session, pid: ProjectId, approval_id: str, edited: dict[str, Any]
) -> dict[str, Any]:
    return as_json(
        approval_service.resolve(
            session,
            pid,
            approval_id,
            decision="approve",
            resolved_by="human:dakh",
            edited_args=edited,
        )
    )


def test_extra_is_stored_and_ignored_by_fingerprint(engine_with_schema: Engine) -> None:
    def propose(extra: dict[str, Any]) -> approval_service.DocPatchRequest:
        return approval_service.request_doc_patch(
            session,
            pid,
            op="link_retarget",
            args=_ARGS,
            diff="-a\n+b\n",
            rationale="r",
            extra=extra,
        )

    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        first = propose({"session_id": "s-1", "turn_no": 1})
        again = propose({"session_id": "s-2", "turn_no": 7})

    assert (first.outcome, again.outcome) == ("created", "duplicate")
    assert first.fingerprint == approval_service.doc_patch_fingerprint("link_retarget", _ARGS)
    assert first.approval is not None and again.approval is not None
    assert first.approval.payload["extra"] == {"session_id": "s-1", "turn_no": 1}
    # duplicate не перезаписывает extra существующего approval
    assert again.approval.payload["extra"] == {"session_id": "s-1", "turn_no": 1}


def test_resolved_event_carries_provenance(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = _PATCH.seed(session, pid)
        approval_id = _contract_propose(
            session, pid, _PATCH, args, requested_by="agent:assist", extra={"session_id": "s-1"}
        )

        result = approval_service.resolve(
            session, pid, approval_id, decision="approve", resolved_by="human:dakh"
        )

        session.flush()
        event = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "approval.resolved")
        ).scalar_one()
        assert event.payload["op"] == "section_patch"
        assert event.payload["proposed_by"] == "agent:assist"
        assert event.payload["session_id"] == "s-1"
        assert event.payload["edited"] is False
        head = CURATOR_OPS["section_patch"].head(session, pid, args)
        assert head is not None and result["revision_id"] == head


def test_edited_args_apply_instead_of_original(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = _PATCH.seed(session, pid)
        approval_id = _contract_propose(session, pid, _PATCH, args)
        edited = {**args, "new_body": "Правленое тело.\n"}

        result = _approve_edited(session, pid, approval_id, edited)

        assert _setup_body(session, pid) == "Правленое тело.\n"
        approval = result["approval"]
        assert approval["status"] == "approved"
        assert approval["decision_comment"] == "edited"
        assert approval["payload"]["args"] == args
        assert approval["payload"]["applied_args"] == edited
        assert "Правленое тело." in approval["payload"]["applied_diff"]
        # Отказа не было: то же предложение память отказа не подавляет.
        _patch(session, pid, "setup", _BODY)
        assert _contract_propose(session, pid, _PATCH, args) != approval_id


def test_edited_args_cannot_change_subject(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = _PATCH.seed(session, pid)
        approval_id = _contract_propose(session, pid, _PATCH, args)

        for subject in ({"anchor": "usage"}, {"doc_key": "other"}):
            with pytest.raises(ValueError, match="меняют предмет"):
                _approve_edited(session, pid, approval_id, {**args, **subject})

        assert _status(session, pid, approval_id) == "pending"
        assert _setup_body(session, pid) == _BODY


def test_edited_args_invalid_keeps_pending(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = _PATCH.seed(session, pid)
        approval_id = _contract_propose(session, pid, _PATCH, args)

        with pytest.raises(CuratorOpError, match="непустая строка"):
            _approve_edited(session, pid, approval_id, {**args, "new_body": " "})

        assert _status(session, pid, approval_id) == "pending"
        assert _setup_body(session, pid) == _BODY


def test_edited_args_only_with_approve(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = _PATCH.seed(session, pid)
        approval_id = _contract_propose(session, pid, _PATCH, args)

        with pytest.raises(ValueError, match="edited_args"):
            approval_service.resolve(
                session,
                pid,
                approval_id,
                decision="deny",
                resolved_by="human:dakh",
                edited_args=args,
            )

        assert _status(session, pid, approval_id) == "pending"


def test_edited_args_respect_stale_base(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = _PATCH.seed(session, pid)
        approval_id = _contract_propose(session, pid, _PATCH, args)
        _patch(session, pid, "setup", _BODY + "Правка человека.\n")

        result = _approve_edited(
            session, pid, approval_id, {**args, "new_body": "Правленое тело.\n"}
        )

        assert result["approval"]["status"] == "expired"
        assert "applied_args" not in result["approval"]["payload"]
        assert _setup_body(session, pid) == _BODY + "Правка человека.\n"


def test_ttl_is_configurable(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        default = _propose(session, pid).approval
        week = approval_service.request_doc_patch(
            session,
            pid,
            op="link_retarget",
            args={**_ARGS, "new": "c.md"},
            diff="-a\n+c\n",
            rationale="r",
            expires_in_hours=168,
        ).approval

    for approval, hours in ((default, 48), (week, 168)):
        assert approval is not None and approval.expires_at is not None
        left = approval.expires_at.replace(tzinfo=UTC) - datetime.now(UTC)
        assert timedelta(hours=hours - 1) < left <= timedelta(hours=hours)


def test_count_pending(engine_with_schema: Engine) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        ids = []
        for new in ("b.md", "c.md", "d.md"):
            approval = _propose(session, pid, args={**_ARGS, "new": new}).approval
            assert approval is not None
            ids.append(approval.approval_id)
        approval_service.resolve(session, pid, ids[0], decision="deny", resolved_by="human:dakh")

        assert approval_service.count_pending(session, pid, ids) == 2
        assert approval_service.count_pending(session, pid, ids[:2]) == 1
        assert approval_service.count_pending(session, pid, []) == 0
        assert approval_service.count_pending(session, ProjectId(pid + 1), ids) == 0


def test_mcp_approval_list_requested_by(
    engine_with_schema: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    from mcp.server.fastmcp import FastMCP

    from cod_doc.mcp.tools import approval_tools

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        pid = _project(session)
        _propose(session, pid)
        approval_service.request_doc_patch(
            session, pid, op="link_retarget", args={**_ARGS, "new": "c.md"}, diff="-a\n+c\n",
            rationale="r", requested_by="agent:assist",
        )  # fmt: skip
    monkeypatch.setattr(approval_tools, "session_factory", lambda project: (factory, None))
    monkeypatch.setattr(approval_tools, "require_project_id", lambda session, project: pid)
    mcp = FastMCP("test")
    approval_tools.register(mcp)
    tool = mcp._tool_manager._tools["approval_list"].fn

    page = json.loads(json.dumps(tool(project="p", requested_by="agent:assist")))
    assert page["total"] == 1
    assert [i["requested_by"] for i in page["items"]] == ["agent:assist"]
    assert tool(project="p")["total"] == 2


@pytest.mark.parametrize(
    "payload", [{"op": 5}, {"args": []}, {"args": "x"}, {"op": "adr_update", "base_revision_id": 1}]
)
def test_a_malformed_proposal_can_still_be_denied(
    engine_with_schema: Engine, payload: dict[str, Any]
) -> None:
    """``approval_request`` принимает любой payload: негодный обязан закрываться отказом."""
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        made = approval_service.request(
            session,
            pid,
            approval_type=approval_service.DOC_PATCH,
            requested_by="human:t",
            payload=payload,
        )
        result = approval_service.resolve(
            session, pid, made.approval_id, decision="deny", resolved_by="human:dakh"
        )
    assert result["approval"]["status"] == "denied"
