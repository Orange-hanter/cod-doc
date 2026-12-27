"""Общие помощники тестов MCP-тулов ``assist_*`` (ASI-030, ASI-031)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner
from mcp.server.fastmcp import FastMCP
from sqlalchemy import select

from cod_doc.cli import main
from cod_doc.config import Config
from cod_doc.domain.entities import AssistSessionStatus
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.mcp.tools import assist_tools
from cod_doc.services import question_service
from cod_doc.services.assist_service import TargetRef, policy, sessions, store

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from cod_doc.domain.ids import ProjectId

LOCAL = policy.Caller("human:alice", None, frozenset())


@pytest.fixture
def assist_demo(tmp_path: Path) -> Iterator[None]:
    """Проект ``demo`` с вопросами Q-001 (owner alice) и Q-002 (owner bob), адаптер scripted."""
    root = tmp_path / "demo"
    root.mkdir()
    res = CliRunner().invoke(main, ["project", "add", str(root), "--name", "demo"])
    assert res.exit_code == 0, res.output
    cfg = Config.load()
    cfg.llm_adapter, cfg.model, cfg.lite_model = "scripted", "main-m", "lite-m"
    cfg.save()
    entry = cfg.get_project("demo")
    assert entry is not None
    factory, engine = db_for_entry(entry)
    with transactional(factory) as s:
        project = ProjectRepository(s).get_by_slug("demo")
        assert project is not None and project.row_id is not None
        for qid, owner in (("Q-001", "alice"), ("Q-002", "bob")):
            question_service.create(
                s, project_id=project.row_id, title=qid, question="?", author="human:alice",
                question_id=qid, owner=owner,
            )  # fmt: skip
    engine.dispose()
    yield


def tool(name: str) -> Callable[..., Any]:
    mcp = FastMCP("test")
    assist_tools.register(mcp)
    fn: Callable[..., Any] = mcp._tool_manager._tools[name].fn
    return fn


def with_db(fn: Callable[[Any, ProjectId], Any]) -> Any:
    """``fn(session, project_id)`` в транзакции проекта ``demo``."""
    entry = Config.load().get_project("demo")
    assert entry is not None
    factory, engine = db_for_entry(entry)
    try:
        with transactional(factory) as s:
            project = ProjectRepository(s).get_by_slug("demo")
            assert project is not None and project.row_id is not None
            return fn(s, project.row_id)
    finally:
        engine.dispose()


def project_uid() -> str:
    return str(
        with_db(lambda s, pid: s.scalar(select(ProjectModel.uid).where(ProjectModel.row_id == pid)))
    )


def closed_assist_session(s: Any, pid: ProjectId) -> None:
    """Закрытая сессия с итогом мимо индекса: индексирует её проверяемый путь."""
    row = store.create_session(
        s, pid, kind="question", ref="Q-900", uid=None, lens="question", author="human:alice",
        title="Q-900", context=[], now=datetime.now(UTC),
    )  # fmt: skip
    row.status, row.summary = AssistSessionStatus.CLOSED, "ротация ключей решена через KMS"


def open_session(ref: str = "question:Q-001") -> str:
    """Сессия на предмет, открытая сервисом; ``session_id``."""
    return str(
        with_db(
            lambda s, pid: (
                sessions.open(
                    s, pid, target=TargetRef.parse(ref), caller=LOCAL, cfg=Config.load()
                ).session_id
            )
        )
    )


def say(
    sid: str, role: str, kind: str, body: str = "", payload: Any = None, *, at: datetime
) -> None:
    """Реплика ``kind`` в ленту сессии ``sid`` с временем ``at``."""

    def add(s: Any, pid: ProjectId) -> None:
        row = store.session_by_id(s, pid, sid)
        assert row is not None
        store.append_message(
            s, row, turn=None, role=role, kind=kind, author=LOCAL.author, body=body,
            payload=payload, now=at,
        )  # fmt: skip

    with_db(add)


def close_session(sid: str, summary: str) -> None:
    with_db(
        lambda s, pid: sessions.close(s, pid, sid, caller=LOCAL, cfg=Config.load(), summary=summary)
    )
