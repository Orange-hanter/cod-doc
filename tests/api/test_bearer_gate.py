"""CLO-036: Bearer-гейт на ``/api/v1`` и streamable-http MCP (RFC 29 §3.8).

MCP гоняется через настоящее ASGI-приложение (``gated_http_app``) в режиме
stateless — так же, как его поднимают демоны: проверяется, что владелец токена,
привязанный гейтом, доходит до тула и до ``activity_service.emit``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from cod_doc.api.auth import RateLimiter
from cod_doc.config import Config, ProjectEntry
from cod_doc.core.project import Project
from cod_doc.domain.entities import Project as ProjectEntity
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import (
    ActivityEventModel,
    ApprovalModel,
    DocumentModel,
    PlanModel,
    PlanSectionModel,
    ProjectModel,
    TaskModel,
)
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import access_service as acc

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, MutableMapping
    from pathlib import Path

ADMIN = "human:root"
MCP_BASE = "http://127.0.0.1:8801"
_MCP_HEADERS = {"accept": "application/json, text/event-stream"}


@pytest.fixture
def project(tmp_path: Path, migrate_db: Callable[[Path], None]) -> tuple[str, Path]:
    """Проект ``demo`` в реестре; вернуть его ``uid`` и путь к БД."""
    repo = tmp_path / "demo-repo"
    (repo / ".cod-doc").mkdir(parents=True)
    db_path = repo / ".cod-doc" / "state.db"
    migrate_db(db_path)
    entry = ProjectEntry(name="demo", path=str(repo))
    Config(api_key="sk-test", model="test/model", base_url="https://x").add_project(entry)
    Project(entry).init()
    engine = make_engine(f"sqlite:///{db_path}")
    with transactional(make_session_factory(engine)) as session:
        ProjectRepository(session).add(
            ProjectEntity(slug="demo", title="Demo", root_path=str(repo), config={})
        )
    engine.dispose()
    return acc.project_uid_for(entry), db_path


@pytest.fixture
def store() -> Iterator[None]:
    acc.init_store()
    yield
    acc._ENGINES.clear()


def _issue(handle: str, project_uid: str | None, role: str | None) -> str:
    factory = acc.open_store()
    assert factory is not None
    with transactional(factory) as s:
        if project_uid and role:
            acc.add_member(s, handle=handle, project_uid=project_uid, role=role, author=ADMIN)
        else:
            acc.add_member(
                s, handle=handle, project_uid="other-project", role="admin", author=ADMIN
            )
        return acc.create_token(s, handle=handle, label="laptop", author=ADMIN).token


def _denials() -> list[dict[str, Any]]:
    factory = acc.open_store()
    assert factory is not None
    with factory() as s:
        rows = s.scalars(
            select(ActivityEventModel).where(ActivityEventModel.kind == "auth.denied")
        ).all()
        return [r.payload for r in rows]


@pytest.fixture
def mcp_client() -> Iterator[TestClient]:
    from cod_doc.mcp import server

    saved = server.mcp.settings.stateless_http
    server.mcp.settings.stateless_http = True
    server.mcp._session_manager = None
    try:
        with TestClient(server.gated_http_app(), base_url=MCP_BASE) as client:
            yield client
    finally:
        server.mcp._session_manager = None
        server.mcp.settings.stateless_http = saved


def _call(client: TestClient, tool: str, token: str | None, **arguments: Any) -> Any:
    headers = dict(_MCP_HEADERS)
    if token is not None:
        headers["authorization"] = f"Bearer {token}"
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }
    return client.post("/mcp", json=body, headers=headers)


def _doc_args(key: str, author: str) -> dict[str, Any]:
    return {
        "project": "demo",
        "doc_key": key,
        "type": "module-spec",
        "status": "draft",
        "title": key,
        "author": author,
    }


def _tool_result(resp: Any) -> tuple[bool, str]:
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    return bool(result.get("isError")), json.dumps(result, ensure_ascii=False)


def _doc_keys(db_path: Path) -> set[str]:
    engine = make_engine(f"sqlite:///{db_path}")
    try:
        with make_session_factory(engine)() as s:
            return set(s.scalars(select(DocumentModel.doc_key)).all())
    finally:
        engine.dispose()


# --- без хранилища доступа: как раньше ----------------------------------------


def test_no_store_mcp_open_as_before(project: tuple[str, Path], mcp_client: TestClient) -> None:
    _uid, db_path = project
    is_error, text = _tool_result(_call(mcp_client, "doc_create", None, **_doc_args("a", "mcp")))
    assert not is_error, text
    assert "a" in _doc_keys(db_path)


# --- с хранилищем: токен обязателен -------------------------------------------


def test_missing_token_is_401_and_logged(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    resp = _call(mcp_client, "doc_list", None, project="demo")
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"].startswith("Bearer")
    assert resp.json()["error"]["code"] == "SYNC-201"
    assert [d["code"] for d in _denials()] == ["SYNC-201"]


def test_wrong_and_revoked_token_rejected(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    uid, _db = project
    token = _issue("alice", uid, "writer")
    assert _call(mcp_client, "doc_list", "cdt_forged", project="demo").status_code == 401
    assert _call(mcp_client, "doc_list", token, project="demo").status_code == 200
    factory = acc.open_store()
    assert factory is not None
    with transactional(factory) as s:
        (row,) = acc.list_tokens(s, "alice")
        acc.revoke_token(s, token_uid=row.uid, author=ADMIN)
    assert _call(mcp_client, "doc_list", token, project="demo").status_code == 401


def test_writer_writes_with_own_author(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    uid, db_path = project
    token = _issue("alice", uid, "writer")
    is_error, text = _tool_result(
        _call(mcp_client, "doc_create", token, **_doc_args("mine", "human:alice"))
    )
    assert not is_error, text
    assert "mine" in _doc_keys(db_path)


def test_foreign_author_rejected_and_rolled_back(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    uid, db_path = project
    token = _issue("alice", uid, "writer")
    is_error, text = _tool_result(
        _call(mcp_client, "doc_create", token, **_doc_args("spoof", "human:bob"))
    )
    assert is_error
    assert "SYNC-202" in text
    assert "spoof" not in _doc_keys(db_path)


def test_reader_cannot_write(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    uid, db_path = project
    token = _issue("alice", uid, "reader")
    is_error, _ = _tool_result(_call(mcp_client, "doc_list", token, project="demo"))
    assert not is_error
    is_error, text = _tool_result(
        _call(mcp_client, "doc_create", token, **_doc_args("r", "human:alice"))
    )
    assert is_error
    assert "SYNC-202" in text
    assert "r" not in _doc_keys(db_path)


def test_non_member_cannot_enter_project(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    token = _issue("mallory", None, None)
    is_error, text = _tool_result(_call(mcp_client, "doc_list", token, project="demo"))
    assert is_error
    assert "не участник" in text


def test_failed_attempts_rate_limited(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    from cod_doc.api.auth import FAILURES_PER_WINDOW

    codes = [
        _call(mcp_client, "doc_list", "cdt_x", project="demo").status_code
        for _ in range(FAILURES_PER_WINDOW + 2)
    ]
    assert codes[:FAILURES_PER_WINDOW] == [401] * FAILURES_PER_WINDOW
    assert codes[FAILURES_PER_WINDOW:] == [429, 429]
    last = _call(mcp_client, "doc_list", "cdt_x", project="demo")
    assert int(last.headers["retry-after"]) > 0
    # блок по частоте — одна запись на окно, а не на каждую попытку
    assert [d["code"] for d in _denials()].count("SYNC-204") == 1


def test_forwarded_for_ignored_from_untrusted_peer(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    # TestClient приходит с адреса "testclient" — не loopback и не доверенный прокси
    headers = {**_MCP_HEADERS, "x-forwarded-for": "198.51.100.9"}
    mcp_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}, headers=headers)
    assert [d["ip"] for d in _denials()] == ["testclient"]


# --- /api/v1 ------------------------------------------------------------------


@pytest.fixture
def web_client() -> Iterator[TestClient]:
    from cod_doc.api.server import app

    with TestClient(app) as client:
        yield client


def test_v1_gated_legacy_api_not(
    project: tuple[str, Path], store: None, web_client: TestClient
) -> None:
    uid, _db = project
    assert web_client.get("/api/v1/projects/demo/search?q=x").status_code == 401
    assert web_client.get("/api/health").status_code == 200
    token = _issue("alice", uid, "reader")
    auth = {"authorization": f"Bearer {token}"}
    assert web_client.get("/api/v1/projects/demo/search?q=x", headers=auth).status_code == 200
    stranger = _issue("mallory", None, None)
    resp = web_client.get(
        "/api/v1/projects/demo/search?q=x", headers={"authorization": f"Bearer {stranger}"}
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["code"] == "SYNC-202"


def test_v1_open_without_store(project: tuple[str, Path], web_client: TestClient) -> None:
    assert web_client.get("/api/v1/projects/demo/search?q=x").status_code == 200


# --- лимитер ------------------------------------------------------------------


def test_v1_write_under_reader_is_403(
    project: tuple[str, Path], store: None, web_client: TestClient
) -> None:
    """DEBT-109: отказ сервиса по роли доходит до клиента с причиной, а не ответом 500."""
    token = _issue("bob", project[0], "reader")
    item = {"file": "a.py", "line": 1, "category": "bug", "severity": "high", "message": "x"}
    resp = web_client.post(
        "/api/v1/projects/demo/findings",
        json={"adapter": "ai_review", "export": {"version": 1, "findings": [item]}},
        headers={"authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["error"]["code"] == "SYNC-202"


def test_rate_limiter_forgets_expired_keys() -> None:
    limiter = RateLimiter(limit=2, window=10.0)
    for i in range(500):
        limiter.hit(f"198.51.100.{i}", now=float(i % 5))
    assert len(limiter) == 500
    limiter.hit("fresh", now=100.0)
    assert len(limiter) == 1


def test_bad_trusted_proxies_does_not_break_requests(
    project: tuple[str, Path], store: None, mcp_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COD_DOC_TRUSTED_PROXIES", "10.0.0.0/33, not-a-net")
    assert _call(mcp_client, "doc_list", None, project="demo").status_code == 401


async def test_websocket_denied_with_close() -> None:
    from cod_doc.api.auth import BearerGate

    async def app(scope: Any, receive: Any, send: Any) -> None:
        pytest.fail("гейт пропустил websocket")

    sent: list[MutableMapping[str, Any]] = []

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    gate = BearerGate(app, protected=lambda _p: True)
    acc.init_store()
    try:
        scope = {"type": "websocket", "path": "/api/v1/x", "headers": [], "client": ("1.2.3.4", 1)}
        await gate(scope, receive, send)
    finally:
        acc._ENGINES.clear()
    assert sent == [{"type": "websocket.close", "code": 1008}]


def test_rate_limiter_window() -> None:
    limiter = RateLimiter(limit=2, window=10.0)
    assert limiter.hit("k", now=0.0) == 0
    assert limiter.hit("k", now=1.0) == 0
    assert limiter.hit("k", now=2.0) > 0
    assert limiter.retry_after("k", now=10.5) == 0


# --- запуск MCP наружу ----------------------------------------------------------


def test_mcp_refuses_public_bind_without_store(monkeypatch: pytest.MonkeyPatch) -> None:
    import click
    import uvicorn

    from cod_doc.mcp import server
    from cod_doc.mcp.tools import _workspace

    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: pytest.fail("не должен стартовать"))
    try:
        with pytest.raises(click.UsageError, match="access init"):
            server.run_mcp_server(
                transport="streamable-http", host="0.0.0.0", port=1, profile="full"
            )
    finally:
        _workspace.set_shared(False)


def test_mcp_public_bind_with_store_and_allowed_host(
    store: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    from cod_doc.mcp import server

    started: list[str] = []
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: started.append(k["host"]))
    security = server.mcp.settings.transport_security
    assert security is not None
    saved = (list(security.allowed_hosts), list(security.allowed_origins))
    try:
        server.run_mcp_server(
            transport="streamable-http",
            host="0.0.0.0",
            port=1,
            profile="full",
            allowed_hosts=("cod-doc.example.dev",),
        )
        assert "cod-doc.example.dev" in security.allowed_hosts
        assert "https://cod-doc.example.dev" in security.allowed_origins
    finally:
        from cod_doc.mcp.tools import _workspace

        security.allowed_hosts[:], security.allowed_origins[:] = saved
        server.mcp._session_manager = None
        _workspace.set_shared(False)
    assert started == ["0.0.0.0"]


# --- роль reader: только тулы чтения ---------------------------------------------


def test_reader_tools_exist() -> None:
    from cod_doc.mcp.access_policy import ASSIST_TURN_TOOLS, QUESTION_ANSWER_TOOLS, READER_TOOLS
    from cod_doc.mcp.profile_counts import catalog

    assert READER_TOOLS - catalog() == set()
    assert QUESTION_ANSWER_TOOLS - catalog() == set()
    assert ASSIST_TURN_TOOLS - catalog() == set()
    assert "tool_call_safe" not in READER_TOOLS


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        # пишет файлы проекции до emit — откат транзакции их бы не вернул
        ("doc_export", {"project": "demo", "doc_key": "x"}),
        # прокси к любому тулу по имени
        ("tool_call_safe", {"tool_name": "doc_list", "args": {"project": "demo"}}),
    ],
)
def test_reader_denied_tools_outside_read_list(
    project: tuple[str, Path],
    store: None,
    mcp_client: TestClient,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    uid, _db = project
    token = _issue("alice", uid, "reader")
    # tool_call_safe заворачивает отказ в свой конверт (ok=false), а не в isError
    _is_error, text = _tool_result(_call(mcp_client, tool, token, **arguments))
    assert "не из списка чтения" in text


# --- ответ на вопрос слабой ролью (0057) ---------------------------------------


def _question_args(author: str, **extra: Any) -> dict[str, Any]:
    return {
        "project": "demo",
        "title": "T",
        "question": "Как?",
        "author": author,
        **extra,
    }


def _question_status(db_path: Path, qid: str) -> tuple[str | None, str | None]:
    from cod_doc.infra.models import OpenQuestionModel

    engine = make_engine(f"sqlite:///{db_path}")
    try:
        with make_session_factory(engine)() as s:
            row = s.scalar(select(OpenQuestionModel).where(OpenQuestionModel.question_id == qid))
            return (row.status if row else None), (row.resolution if row else None)
    finally:
        engine.dispose()


def test_reader_answers_addressed_question(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    uid, db_path = project
    writer = _issue("walt", uid, "writer")
    reader = _issue("r", uid, "reader")
    is_error, text = _tool_result(
        _call(mcp_client, "question_create", writer, **_question_args("human:walt", owner="r"))
    )
    assert not is_error, text
    is_error, text = _tool_result(
        _call(
            mcp_client,
            "question_resolve",
            reader,
            project="demo",
            question_id="Q-001",
            resolution="Адресован — можно",
            author="human:r",
        )
    )
    assert not is_error, text
    assert _question_status(db_path, "Q-001") == ("resolved", "Адресован — можно")


@pytest.mark.parametrize("owner", [None, "someone-else"])
def test_reader_cannot_answer_unaddressed_question(
    project: tuple[str, Path], store: None, mcp_client: TestClient, owner: str | None
) -> None:
    uid, _db = project
    writer = _issue("walt", uid, "writer")
    reader = _issue("r", uid, "reader")
    is_error, text = _tool_result(
        _call(mcp_client, "question_create", writer, **_question_args("human:walt", owner=owner))
    )
    assert not is_error, text
    is_error, text = _tool_result(
        _call(
            mcp_client,
            "question_resolve",
            reader,
            project="demo",
            question_id="Q-001",
            resolution="попытка",
            author="human:r",
        )
    )
    assert is_error
    assert "не адресован" in text
    assert _question_status(_db, "Q-001")[0] == "open"


def test_reader_cannot_still_edit_or_address_questions(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    """Право на ответ не открывает правку вопроса и переадресацию."""
    uid, _db = project
    token = _issue("r", uid, "reader")
    for tool, extra in (
        ("question_update", {"question_id": "Q-001", "owner": "r"}),
        ("question_create", {}),
    ):
        args = _question_args("human:r", **extra)
        is_error, text = _tool_result(_call(mcp_client, tool, token, **args))
        assert is_error, tool
        assert "не из списка чтения/ответов" in text


def test_responder_answers_any_question(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    uid, db_path = project
    writer = _issue("walt", uid, "writer")
    responder = _issue("po", uid, "responder")
    for owner in (None, "someone-else"):
        is_error, text = _tool_result(
            _call(
                mcp_client, "question_create", writer, **_question_args("human:walt", owner=owner)
            )
        )
        assert not is_error, text
    for qid in ("Q-001", "Q-002"):
        is_error, text = _tool_result(
            _call(
                mcp_client,
                "question_resolve",
                responder,
                project="demo",
                question_id=qid,
                resolution="PO отвечает",
                author="human:po",
            )
        )
        assert not is_error, text
        assert _question_status(db_path, qid) == ("resolved", "PO отвечает")


def test_responder_cannot_write_docs(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    uid, _db = project
    token = _issue("po", uid, "responder")
    is_error, _ = _tool_result(_call(mcp_client, "doc_list", token, project="demo"))
    assert not is_error
    is_error, text = _tool_result(
        _call(mcp_client, "doc_create", token, **_doc_args("r", "human:po"))
    )
    # режется тул-гейтом, до check_write: иначе тул бы уже отработал
    assert is_error
    assert "роль 'responder' в 'demo': тул doc_create не из списка чтения/ответов" in text
    assert "r" not in _doc_keys(_db)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        # пишет файлы проекции до emit — гейт обязан стоять до запуска тула
        ("doc_export", {"project": "demo", "doc_key": "x"}),
        # прокси к любому тулу по имени
        ("tool_call_safe", {"tool_name": "doc_list", "args": {"project": "demo"}}),
    ],
)
def test_responder_denied_tools_outside_read_list(
    project: tuple[str, Path],
    store: None,
    mcp_client: TestClient,
    tool: str,
    arguments: dict[str, Any],
) -> None:
    """Гейт по имени тула стоит и для responder'а: emit откатит запись, но не
    побочные эффекты до неё (файлы, сеть, LLM)."""
    uid, _db = project
    token = _issue("po", uid, "responder")
    _is_error, text = _tool_result(_call(mcp_client, tool, token, **arguments))
    assert "роль 'responder' в 'demo'" in text
    assert "не из списка чтения/ответов" in text


def test_responder_resolves_only_question_answer_proposals(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    """ASI-039: ``approval_resolve`` открыт слабой роли по имени, право решает операция."""
    from cod_doc.mcp.access_policy import QUESTION_ANSWER_TOOLS
    from cod_doc.services import approval_service, question_service

    assert "approval_resolve" in QUESTION_ANSWER_TOOLS
    uid, db_path = project
    token = _issue("po", uid, "responder")
    engine = make_engine(f"sqlite:///{db_path}")
    try:
        with transactional(make_session_factory(engine)) as session:
            row = ProjectRepository(session).get_by_slug("demo")
            assert row is not None and row.row_id is not None
            qid = question_service.create(
                session, project_id=row.row_id, title="T", question="Как?", author="human:walt"
            ).question_id
            ids = {}
            for op, args in (
                ("question_answer", {"question_id": qid, "resolution": "PO решил"}),
                ("section_patch", {"doc_key": "guide", "anchor": "setup", "new_body": "x\n"}),
            ):
                proposal = approval_service.request_doc_patch(
                    session,
                    row.row_id,
                    op=op,
                    args=args,
                    diff="+\n",
                    rationale="r",
                    requested_by="agent:assist",
                ).approval
                assert proposal is not None
                ids[op] = proposal.approval_id
    finally:
        engine.dispose()

    def resolve(op: str) -> tuple[bool, str]:
        return _tool_result(
            _call(
                mcp_client,
                "approval_resolve",
                token,
                project="demo",
                approval_id=ids[op],
                decision="approve",
                resolved_by="human:po",
            )
        )

    is_error, text = resolve("section_patch")
    assert is_error
    assert "роль 'responder' не позволяет запись" in text
    is_error, text = resolve("question_answer")
    assert not is_error, text
    assert _question_status(db_path, qid) == ("resolved", "PO решил")


def test_kind_prefix_must_match_handle(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    uid, db_path = project
    token = _issue("alice", uid, "writer")
    for author in ("system:alice", "agent:alice", "routine:alice"):
        is_error, text = _tool_result(
            _call(mcp_client, "doc_create", token, **_doc_args(author, author))
        )
        assert is_error, author
        assert "не принадлежит токену" in text
    assert _doc_keys(db_path) == set()


def _event_authors(db_path: Path) -> dict[str, tuple[str | None, str]]:
    engine = make_engine(f"sqlite:///{db_path}")
    try:
        with make_session_factory(engine)() as s:
            rows = s.scalars(select(ActivityEventModel).order_by(ActivityEventModel.ts))
            return {r.kind: (r.actor_id, r.actor_kind) for r in rows}
    finally:
        engine.dispose()


def _add_agent(owner: str, name: str) -> None:
    factory = acc.open_store()
    assert factory is not None
    with transactional(factory) as s:
        acc.add_agent(s, owner=owner, name=name, author=ADMIN)


def _unnamed(key: str) -> dict[str, Any]:
    return {k: v for k, v in _doc_args(key, "").items() if k != "author"}


@pytest.mark.parametrize(
    ("agents", "expected"),
    [
        ([], ("human:alice", "human")),
        (["claude-code"], ("agent:alice/claude-code", "agent")),
        (["claude-code", "cursor"], ("human:alice", "human")),
    ],
)
def test_write_without_author_is_signed_by_the_token_owner(
    project: tuple[str, Path],
    store: None,
    mcp_client: TestClient,
    agents: list[str],
    expected: tuple[str, str],
) -> None:
    """CLO-054: ``author`` не назван или стоит по умолчанию — пишет владелец токена."""
    uid, db_path = project
    token = _issue("alice", uid, "writer")
    for name in agents:
        _add_agent("alice", name)
    calls = {"omitted": _unnamed("omitted"), "default": _doc_args("default", "mcp")}
    for key, args in calls.items():
        is_error, text = _tool_result(_call(mcp_client, "doc_create", token, **args))
        assert not is_error, text
        assert _event_authors(db_path)["doc.created"] == expected, key
    # Тот же автор и через прокси вызова.
    is_error, text = _tool_result(
        _call(mcp_client, "tool_call_safe", token, tool_name="doc_create", args=_unnamed("proxied"))
    )
    assert '\\"ok\\": true' in text or '"ok": true' in text, text
    assert "proxied" in _doc_keys(db_path)


def test_named_foreign_author_is_still_rejected(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    uid, db_path = project
    token = _issue("alice", uid, "writer")
    _add_agent("alice", "claude-code")
    is_error, text = _tool_result(
        _call(mcp_client, "doc_create", token, **_doc_args("x", "claude-status-sync"))
    )
    assert is_error and "SYNC-202" in text
    assert _doc_keys(db_path) == set()


def test_read_only_token_without_author_is_refused_by_role(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    """У токена чтения законных авторов нет: ответ — SYNC-202, а не сбой подстановки."""
    uid, db_path = project
    _issue("alice", uid, "writer")
    factory = acc.open_store()
    assert factory is not None
    with transactional(factory) as s:
        acc.oidc_link(s, handle="alice", sub="sub-1", author=ADMIN)
        token = acc.create_token(
            s, handle="alice", label="viewer", author=ADMIN, read_only=True
        ).token
    is_error, text = _tool_result(_call(mcp_client, "doc_create", token, **_unnamed("x")))
    assert is_error and "SYNC-202" in text, text
    assert _doc_keys(db_path) == set()


def test_without_a_token_the_default_author_stays(
    project: tuple[str, Path], mcp_client: TestClient
) -> None:
    _, db_path = project
    is_error, text = _tool_result(_call(mcp_client, "doc_create", None, **_unnamed("local")))
    assert not is_error, text
    assert _event_authors(db_path)["doc.created"] == ("mcp", "system")


def _approval_id(db_path: Path) -> str:
    engine = make_engine(f"sqlite:///{db_path}")
    try:
        with make_session_factory(engine)() as s:
            return s.scalars(select(ApprovalModel.approval_id)).one()
    finally:
        engine.dispose()


def _stale_lock(db_path: Path) -> None:
    """Задача, замок которой истёк: ``project_repair`` снимает его сам."""
    engine = make_engine(f"sqlite:///{db_path}")
    with transactional(make_session_factory(engine)) as s:
        pid = s.scalars(select(ProjectModel.row_id)).one()
        plan = PlanModel(project_id=pid, scope="pl")
        s.add(plan)
        s.flush()
        section = PlanSectionModel(plan_id=plan.row_id, letter="A", title="A", slug="A", position=0)
        s.add(section)
        s.flush()
        s.add(
            TaskModel(
                project_id=pid,
                task_id="T-001",
                plan_id=plan.row_id,
                section_id=section.row_id,
                title="T",
                status="in_progress",
                type="feature",
                priority="medium",
                checked_out_by="agent:gone",
                checked_out_at=datetime.now(UTC) - timedelta(days=30),
            )
        )
    engine.dispose()


def test_tools_without_author_work_under_a_token(
    project: tuple[str, Path], store: None, mcp_client: TestClient
) -> None:
    """CLO-055: тулы, которым автора не передать, под токеном не падают на его проверке."""
    uid, db_path = project
    token = _issue("alice", uid, "writer")
    _add_agent("alice", "claude-code")

    def call(tool: str, **args: Any) -> str:
        is_error, text = _tool_result(_call(mcp_client, tool, token, project="demo", **args))
        assert not is_error, f"{tool}: {text}"
        return text

    args = _unnamed("guide")
    del args["project"]
    call("doc_create", **args)
    call(
        "doc_add_section",
        doc_key="guide",
        anchor="intro",
        heading="Intro",
        level=2,
        position=0,
        body="См. [[doc:guide]] и [нет](missing.md).",
    )
    call("link_sync", doc_key="guide", anchor="intro")
    assert '"broken": 1' in call("link_verify", doc_key="guide", anchor="intro").replace("\\", "")
    call("question_verify")
    call("relation_verify")
    call("doc_backfill_projection")
    call("routine_create", name="r1", check_name="approval_stale", trigger="manual")
    call("routine_update_status", name="r1", enabled=False)
    call("routine_update_status", name="r1", enabled=True)
    call("routine_run_now", name="r1")
    call("routine_delete", name="r1")
    call("approval_request", approval_type="manual", requested_by="agent:alice/claude-code")
    call("approval_cancel", approval_id=_approval_id(db_path), reason="проверка")
    _stale_lock(db_path)
    text = call("project_repair", dry_run=False)
    assert "SYNC-202" not in text

    authors = _event_authors(db_path)
    owner = ("agent:alice/claude-code", "agent")
    for kind in ("approval.cancelled", "project.repaired", "task.released"):
        assert authors[kind] == owner, kind


def test_require_auth_without_store_is_503(
    project: tuple[str, Path], mcp_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COD_DOC_REQUIRE_AUTH", "1")
    resp = _call(mcp_client, "doc_list", None, project="demo")
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "SYNC-205"
    assert "access init" in resp.json()["error"]["message"]


# --- /healthz: проба контейнера без токена --------------------------------------


def test_healthz_answers_without_token(store: None, mcp_client: TestClient) -> None:
    """Healthcheck контейнера не носит токен: раньше он бил в ``/mcp`` и логировал 401 раз в 30 с."""
    resp = mcp_client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}
    assert _denials() == []


def test_healthz_503_when_required_store_missing(
    mcp_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Сломанное хранилище доступа — не «жив»: прежняя проба принимала и 503."""
    monkeypatch.setenv("COD_DOC_REQUIRE_AUTH", "1")
    resp = mcp_client.get("/healthz")
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "SYNC-205"


def test_only_get_healthz_is_open(store: None, mcp_client: TestClient) -> None:
    assert mcp_client.post("/healthz").status_code == 401
    assert mcp_client.get("/health").status_code == 401
    assert mcp_client.get("/healthz/x").status_code == 401


def test_tool_names_parsing() -> None:
    from cod_doc.mcp.server import _tool_names

    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "doc_get"}}
    assert _tool_names(json.dumps(call).encode()) == {"doc_get"}
    batch = [call, {**call, "params": {"name": "doc_create"}}, {"method": "tools/list"}]
    assert _tool_names(json.dumps(batch).encode()) == {"doc_get", "doc_create"}
    weird = {**call, "params": {"name": ["doc_get"]}}
    assert _tool_names(json.dumps(weird).encode()) == {"\x00"}
    assert _tool_names(b"not json") == frozenset()
