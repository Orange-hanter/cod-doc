"""DEBT-081: ключи реальных ответов совпадают с ``TypedDict``, схемы тулов — с enum'ами."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, NotRequired, get_origin, get_type_hints

import pytest
from mcp.server.fastmcp import FastMCP

from cod_doc.domain.entities import (
    ApprovalDecision,
    ApprovalStatus,
    ApprovalType,
    FindingStatus,
    OnFinding,
    Priority,
    QuestionLinkKind,
    QuestionStatus,
    RoutineCatchUp,
    RoutineConcurrency,
    RoutineTrigger,
)
from cod_doc.infra.db import make_session_factory
from cod_doc.infra.models import ProjectModel
from cod_doc.mcp.tools import approval_tools, finding_tools, question_tools, routine_tools
from cod_doc.services import (
    activity_service,
    adr_service,
    approval_service,
    finding_service,
    question_service,
    relation_service,
    revision_service,
    routine_service,
)
from cod_doc.services.curator_ops import CURATOR_OPS

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from sqlalchemy import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


@pytest.fixture
def seeded(engine_with_schema: Engine) -> Iterator[tuple[Session, ProjectId]]:
    with make_session_factory(engine_with_schema)() as session:
        now = datetime.now(UTC)
        project = ProjectModel(slug="p", title="p", root_path="/tmp/p", created=now, updated=now)
        session.add(project)
        session.flush()
        yield session, project.row_id


def _keys(shape: type) -> tuple[set[str], set[str]]:
    """Обязательные и все ключи; ``__required_keys__`` не видит строковый ``NotRequired``."""
    hints = get_type_hints(shape, include_extras=True)
    return {k for k, hint in hints.items() if get_origin(hint) is not NotRequired}, set(hints)


def _assert_keys(payload: Mapping[str, object], shape: type) -> None:
    required, known = _keys(shape)
    assert required <= set(payload) <= known, shape.__name__


def test_serializers_match_their_typed_dicts(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    question = question_service.create(
        session, project_id=pid, title="t", question="q", author="human:t", options=[("a", None)]
    )
    _assert_keys(
        question_service.question_to_dict(session, question), question_service.QuestionPayload
    )

    approval = approval_service.request(
        session, pid, approval_type="doc_patch", requested_by="agent:t"
    )
    _assert_keys(approval_service.to_dict(approval), approval_service.ApprovalPayload)

    finding_service.ingest_findings(
        session,
        project_id=pid,
        source_run_id="r1",
        seeds=[finding_service.FindingSeed("fp", "routine", "t", "low")],
    )
    found = finding_service.list_findings(session, pid)
    _assert_keys(found[0], finding_service.FindingPayload)

    routine = routine_service.create(
        session,
        pid,
        name="r",
        check_name=next(iter(routine_service.CHECK_CATALOG)),
        cron="0 0 * * *",
    )
    _assert_keys(routine_tools._routine_to_dict(routine), routine_tools.RoutinePayload)

    adr = adr_service.create(session, project_id=pid, title="t", adr_id="ADR-001")
    _assert_keys(adr_service.adr_to_dict(session, adr), adr_service.AdrDetailPayload)
    _assert_keys(
        adr_service.adr_to_dict(session, adr, include_backlinks=True), adr_service.AdrCardPayload
    )

    revision = revision_service.list_for_project(session, pid)[0]
    _assert_keys(
        revision_service.history_to_dict(revision), revision_service.RevisionHistoryPayload
    )
    _assert_keys(revision_service.feed_to_dict(revision), revision_service.RevisionFeedPayload)
    _assert_keys(revision_service.revision_to_dict(revision), revision_service.RevisionPayload)

    events = activity_service.list_events(session, pid)
    _assert_keys(events["items"][0], activity_service.ActivityEventPayload)

    types = relation_service.relation_types(session, project_id=pid)
    _assert_keys(relation_service.type_info_to_dict(types[0]), relation_service.RelationTypePayload)


@pytest.mark.parametrize("name", sorted(CURATOR_OPS))
def test_curator_op_params_match_args_typed_dict(name: str) -> None:
    """``Params`` (allowlist) и ``TypedDict`` операции перечисляют одни ключи."""
    op: Any = CURATOR_OPS[name]
    required, known = _keys(op.args)
    assert required == set(op.params.required)
    assert known - required == set(op.params.optional)


@pytest.mark.parametrize(
    ("module", "tool", "param", "enum"),
    [
        (approval_tools, "approval_request", "approval_type", ApprovalType),
        (approval_tools, "approval_list", "status", ApprovalStatus),
        (approval_tools, "approval_resolve", "decision", ApprovalDecision),
        (finding_tools, "finding_list", "status", FindingStatus),
        (question_tools, "question_create", "priority", Priority),
        (question_tools, "question_list", "status", QuestionStatus),
        (question_tools, "question_link", "to_kind", QuestionLinkKind),
        (routine_tools, "routine_create", "trigger", RoutineTrigger),
        (routine_tools, "routine_create", "on_finding", OnFinding),
        (routine_tools, "routine_create", "concurrency", RoutineConcurrency),
        (routine_tools, "routine_create", "catch_up", RoutineCatchUp),
    ],
)
async def test_tool_schema_lists_enum_members(
    module: Any, tool: str, param: str, enum: type
) -> None:
    mcp = FastMCP("zone-c")
    module.register(mcp)
    schema = {t.name: t.inputSchema for t in await mcp.list_tools()}[tool]
    prop = schema["properties"][param]
    for branch in prop.get("anyOf", [prop]):
        if "$ref" in branch:
            prop = schema["$defs"][branch["$ref"].rsplit("/", 1)[-1]]
        elif "enum" in branch:
            prop = branch
    assert set(prop["enum"]) == {m.value for m in enum}  # type: ignore[attr-defined]
