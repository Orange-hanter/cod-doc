"""ASI-049: веб-панель ассистента — пробелы, ход, лента, отмена (RFC 37 §16, §22.3).

Ход исполняется в фоне (``assist_service.background``), поэтому клиент — ``with
TestClient(app)``: один цикл событий на весь тест, задача хода переживает запрос.
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from cod_doc.api import deps
from cod_doc.api.server import app
from cod_doc.api.web.pages.assist import GAPS_DEFAULT_TEXT
from cod_doc.config import Config
from cod_doc.domain.entities import AssistAccessLevel, AssistMode, DocumentStatus, DocumentType
from cod_doc.infra.db import transactional
from cod_doc.infra.models import (
    ApprovalModel,
    AssistMessageModel,
    AssistSessionModel,
    AssistTurnModel,
)
from cod_doc.services import access_service as acc
from cod_doc.services import (
    assist_service,
    comment_service,
    doc_service,
    llm_spend,
    oidc_service,
    question_service,
)
from cod_doc.services.assist_service import (
    AssistAccessError,
    AssistBudgetError,
    AssistDisabledError,
    AssistLLMUnavailableError,
    AssistPrivacyError,
    AssistTargetError,
    TargetRef,
    background,
    policy,
)
from cod_doc.services.assist_service.lenses import LENSES
from tests._ask_cli import ANSWER, READ, READY, script
from tests._assist_mcp import LOCAL, assist_demo, open_session, say, with_db  # noqa: F401
from tests._scripted_adapter import ScriptedAdapter, json_action, scripted_registered

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cod_doc.agent.adapters.base import ChatResponse

HX = {"HX-Request": "true"}
ADMIN = "human:root"
SUB = "sub-alice-1"


@pytest.fixture
def demo(assist_demo: None) -> None:  # noqa: F811
    """``demo`` из ``assist_demo`` плюс Q-003 без владельца (пробел ``question.no_owner``)."""

    def add(s: Any, pid: int) -> None:
        question_service.create(
            s, project_id=pid, title="Q-003", question="?", author="human:alice",
            question_id="Q-003",
        )  # fmt: skip

    with_db(add)


@pytest.fixture
def client(demo: None) -> Iterator[TestClient]:
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _count(model: Any) -> int:
    return int(with_db(lambda s, _pid: s.scalar(select(func.count()).select_from(model))))


def _wait_idle() -> None:
    for _ in range(500):
        if not background.active():
            return
        time.sleep(0.01)
    pytest.fail("фоновый ход не завершился")


def _gate(release: threading.Event, then: dict[str, Any]) -> Any:
    """Шаг сценария, ждущий ``release`` из потока теста (цикл событий — в другом потоке)."""
    resp = json_action(then)

    async def step() -> ChatResponse:
        while not release.is_set():
            await asyncio.sleep(0.01)
        return resp

    return step


def _post_turn(client: TestClient, *, headers: dict[str, str] | None = HX, **form: str) -> Any:
    data = {"kind": "question", "ref": "Q-001", "mode": "discuss", "text": "что решено?"} | form
    return client.post("/p/demo/assist/turn", data=data, headers=headers or {})


def test_panel_renders_gaps_without_creating_session(client: TestClient) -> None:
    r = client.get("/p/demo/assist/panel", params={"kind": "question", "ref": "Q-003"})
    assert r.status_code == 200, r.text
    assert "question.no_owner" in r.text
    assert 'id="assist-live"' in r.text
    assert _count(AssistSessionModel) == 0


def test_panel_without_lens_is_stub_with_sessions_link(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Заглушка — вид предмета без линзы; все виды уже с линзами, поэтому одну снимаем."""
    monkeypatch.delitem(LENSES, "revision")
    r = client.get("/p/demo/assist/panel", params={"kind": "revision", "ref": "r1"})
    assert r.status_code == 200, r.text
    assert 'href="/p/demo/assist"' in r.text
    assert client.get("/p/demo/assist/panel", params={"kind": "nope"}).status_code == 404


def test_project_panel_is_live(client: TestClient) -> None:
    """ASI-076: линза project зарегистрирована — вместо заглушки живая панель."""
    r = client.get("/p/demo/assist/panel", params={"kind": "project", "screen": "tasks_list"})
    assert r.status_code == 200, r.text
    assert 'id="assist-live"' in r.text
    assert "пока недоступен" not in r.text


def test_cite_href_is_internal_only() -> None:
    from cod_doc.api.web.assist_view import ref_href as _ref_href

    assert _ref_href("demo", "url:javascript:alert(1)") == ""
    assert _ref_href("demo", "question:Q-001") == "/p/demo/questions/Q-001"


def test_gaps_counter(client: TestClient) -> None:
    r = client.get("/p/demo/assist/gaps", params={"kind": "question", "ref": "Q-003"})
    assert r.status_code == 200
    assert 'id="assist-gaps"' in r.text


def test_turn_post_creates_session_and_schedules_job(client: TestClient) -> None:
    release = threading.Event()
    adapter = ScriptedAdapter([_gate(release, READ), json_action(READY), json_action(ANSWER)])
    with scripted_registered(adapter):
        r = _post_turn(client)
        assert r.status_code == 200, r.text
        assert 'id="assist-live"' in r.text
        assert "hx-trigger" in r.text and "every 2s" in r.text
        names = {t.get_name() for t in background._TASKS}
        assert "assist-turn-demo/AS-001/1" in names
        s_row, turn = with_db(
            lambda s, _pid: (
                s.scalars(select(AssistSessionModel)).one().status,
                s.scalars(select(AssistTurnModel)).one().status,
            )
        )
        assert s_row == "open"
        assert turn in ("queued", "running")
        user = with_db(
            lambda s, _pid: s.scalars(
                select(AssistMessageModel).where(AssistMessageModel.role == "user")
            ).one()
        )
        assert user.author == "human:web"
        assert "что решено?" in r.text  # реплика пользователя OOB-вставкой в ленту
        release.set()
        _wait_idle()


def test_turn_without_htmx_redirects_to_session_page(client: TestClient) -> None:
    with scripted_registered(script(READ, READY, ANSWER)):
        r = _post_turn(client, headers=None)
        assert r.status_code == 303
        assert r.headers["location"] == "/p/demo/assist/AS-001"
        _wait_idle()


def test_messages_after_seq_returns_only_new(client: TestClient) -> None:
    with scripted_registered(script(READ, READY, ANSWER)):
        _post_turn(client)
        _wait_idle()
    user_seq = with_db(
        lambda s, _pid: s.scalars(
            select(AssistMessageModel.seq).where(AssistMessageModel.role == "user")
        ).one()
    )
    r = client.get(f"/p/demo/assist/AS-001/messages?after={user_seq}", headers=HX)
    assert r.status_code == 200, r.text
    assert "что решено?" not in r.text  # реплика пользователя уже в ленте
    assert "Решено" in r.text
    assert '<span class="l-cite-id">E1</span>' in r.text
    assert 'id="assist-live"' in r.text
    assert "hx-trigger" not in r.text


def test_second_turn_returns_busy_fragment(client: TestClient) -> None:
    release = threading.Event()
    adapter = ScriptedAdapter([_gate(release, READ), json_action(READY), json_action(ANSWER)])
    with scripted_registered(adapter):
        assert _post_turn(client).status_code == 200
        r = _post_turn(client, text="ещё")
        assert r.status_code == 200, r.text
        assert r.headers["X-Assist-State"] == "busy"
        assert "идёт ход" in r.text
        assert _post_turn(client, headers=None, text="ещё").status_code == 409
        release.set()
        _wait_idle()


def _queued_turn(author: str) -> None:
    caller = policy.Caller(author, None, frozenset())
    with_db(
        lambda s, pid: assist_service.turn_start(
            s,
            pid,
            text="x",
            mode=AssistMode.DISCUSS,
            caller=caller,
            target=TargetRef("question", "Q-001"),
            cfg=Config.load(),
        )
    )


def test_cancel_sets_flag_and_refreshes_live(client: TestClient) -> None:
    _queued_turn("human:web")
    r = client.post("/p/demo/assist/AS-001/turns/1/cancel?after=1", headers=HX)
    assert r.status_code == 200, r.text
    assert 'id="assist-live"' in r.text
    assert with_db(lambda s, _pid: s.scalars(select(AssistTurnModel)).one().cancel_requested)


@pytest.mark.parametrize(
    ("exc", "status", "state", "check"),
    [
        (AssistDisabledError(), 404, None, None),
        (AssistTargetError("question", "Q-404"), 404, None, None),
        (
            AssistBudgetError("project", datetime(2030, 1, 2, 3, 4, tzinfo=UTC)),
            200,
            "budget",
            "2030-01-02 03:04",
        ),
        (AssistLLMUnavailableError("нет ключа"), 200, "llm", 'type="submit" disabled'),
        (AssistPrivacyError("question:Q-001", "llm-ignore"), 200, "privacy", "llm-ignore"),
        (AssistAccessError("writer"), 403, None, None),
    ],
)
def test_errors_map_to_states(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    status: int,
    state: str | None,
    check: str | None,
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise exc

    monkeypatch.setattr(assist_service, "turn_start", boom)
    with scripted_registered(script()):
        r = _post_turn(client)
    assert r.status_code == status, r.text
    assert r.headers.get("X-Assist-State") == state
    if check is not None:
        assert check in r.text
    if state == "privacy":
        assert "l-composer" not in r.text
    assert _count(AssistTurnModel) == 0


# --- под OIDC-сессией (образец — tests/api/test_web_session_gate.py) -------------------


@pytest.fixture
def oidc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from cod_doc.api.web_session import _GATE_CACHE

    monkeypatch.setenv("COD_DOC_OIDC_ISSUER", "https://idp.example")
    monkeypatch.setenv("COD_DOC_OIDC_CLIENT_ID", "cid")
    monkeypatch.setenv("COD_DOC_OIDC_CLIENT_SECRET", "sec")
    monkeypatch.setenv("COD_DOC_OIDC_REDIRECT_URI", "https://x.example/auth/oidc/callback")
    monkeypatch.setattr(acc, "registry_project_uids", lambda: {"demo": "p1"})
    monkeypatch.setattr(acc, "project_uid_for_slug", lambda slug: "p1" if slug == "demo" else None)
    acc.init_store()
    _GATE_CACHE.clear()
    yield
    _GATE_CACHE.clear()
    acc._ENGINES.clear()


def _login_as(client: TestClient, role: str) -> None:
    """alice — ``role`` в demo; кука сессии выдаётся напрямую, без провайдера."""
    factory = acc.open_store()
    assert factory is not None
    with transactional(factory) as s:
        acc.add_member(s, handle="alice", project_uid="p1", role=role, author=ADMIN)
        acc.oidc_link(s, handle="alice", sub=SUB, author=ADMIN)
    identity = oidc_service.login_with_store(factory, sub=SUB, ip="1.2.3.4")
    assert identity is not None
    cookie = oidc_service.issue_session_value(
        oidc_service.session_key(factory), actor_uid=identity.actor_uid, handle=identity.handle
    )
    client.cookies.set(oidc_service.SESSION_COOKIE, cookie)


@pytest.mark.usefixtures("oidc")
def test_cancel_foreign_turn_as_writer_is_403(client: TestClient) -> None:
    _queued_turn("human:bob")
    _login_as(client, "writer")
    r = client.post("/p/demo/assist/AS-001/turns/1/cancel", headers=HX)
    assert r.status_code == 403, r.text
    assert not with_db(lambda s, _pid: s.scalars(select(AssistTurnModel)).one().cancel_requested)


@pytest.mark.usefixtures("oidc")
def test_reader_turn_on_foreign_question_is_403(client: TestClient) -> None:
    _login_as(client, "reader")
    with scripted_registered(script()):
        r = _post_turn(client, ref="Q-002")  # Q-002 адресован bob
    assert r.status_code == 403, r.text
    assert _count(AssistTurnModel) == 0


@pytest.mark.usefixtures("oidc")
def test_responder_turn_on_question_is_allowed(client: TestClient) -> None:
    _login_as(client, "responder")
    with scripted_registered(script(READ, READY, ANSWER)):
        r = _post_turn(client, ref="Q-002")
        assert r.status_code == 200, r.text
        assert r.headers.get("X-Assist-State") is None
        _wait_idle()
    user = with_db(
        lambda s, _pid: s.scalars(
            select(AssistMessageModel).where(AssistMessageModel.role == "user")
        ).one()
    )
    assert user.author == "human:alice"


# --- ASI-056: быстрые действия линзы и «Разобрать» ------------------------------------


def _set_level(level: AssistAccessLevel) -> None:
    with_db(
        lambda s, pid: policy.policy_set(
            s, pid, caller=LOCAL, access_level=level, cfg=Config.load()
        )
    )


_ACTION_FORM = re.compile(
    r'<form class="l-assist-action"[^>]*data-action="([^"]+)"(.*?)</form>', re.S
)


def _action_forms(html: str) -> dict[str, str]:
    """Формы готовых ходов панели: ``data-action`` → разметка формы."""
    return dict(_ACTION_FORM.findall(html))


def _panel(client: TestClient, ref: str = "Q-001") -> str:
    r = client.get("/p/demo/assist/panel", params={"kind": "question", "ref": ref})
    assert r.status_code == 200, r.text
    return r.text


def test_panel_renders_quick_actions_for_mode(client: TestClient) -> None:
    _set_level(AssistAccessLevel.DRAFT)
    forms = _action_forms(_panel(client, "Q-003"))
    for action in LENSES["question"].actions:
        form = forms[action.name]
        assert action.label in form
        assert 'name="mode" value="generate"' in form
        assert f'name="text" value="{action.text}"' in form
        assert 'name="ref" value="Q-003"' in form
    assert 'name="mode" value="generate"' in forms["gaps"]

    _set_level(AssistAccessLevel.READ)
    forms = _action_forms(_panel(client, "Q-003"))
    assert set(forms) == {"gaps"}
    assert "Разобрать" in forms["gaps"]
    assert 'name="mode" value="discuss"' in forms["gaps"]
    assert f'name="text" value="{GAPS_DEFAULT_TEXT}"' in forms["gaps"]


def test_quick_action_post_starts_turn(client: TestClient) -> None:
    _set_level(AssistAccessLevel.DRAFT)
    form = _action_forms(_panel(client))["draft_adr"]
    data = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', form))
    with scripted_registered(script(READ, READY, ANSWER)):
        r = client.post("/p/demo/assist/turn", data=data, headers=HX)
        assert r.status_code == 200, r.text
        _wait_idle()
    turn_mode, text = with_db(
        lambda s, _pid: (
            s.scalars(select(AssistTurnModel)).one().mode,
            s.scalars(
                select(AssistMessageModel.body).where(AssistMessageModel.role == "user")
            ).one(),
        )
    )
    assert turn_mode == "generate"
    assert text == LENSES["question"].actions[1].text


def test_gap_button_hidden_when_no_gaps(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        assist_service, "gaps", lambda _s, _p, t: assist_service.GapCard(t, "question", ())
    )
    html = _panel(client)
    assert "gaps" not in _action_forms(html)
    assert "Разобрать" not in html
    assert "Пробелов нет" in html


@pytest.mark.usefixtures("oidc")
def test_responder_sees_only_question_answer_action(client: TestClient) -> None:
    _set_level(AssistAccessLevel.DRAFT)
    _login_as(client, "responder")
    forms = _action_forms(_panel(client, "Q-002"))
    quick = {n: f for n, f in forms.items() if n != "gaps"}
    assert [n for n, f in quick.items() if 'name="mode" value="generate"' in f] == [
        "propose_answer"
    ]


# --- ASI-060: «нечем считать» — панель работает, композер выключен с причиной -----------

_DISABLED_TEXTAREA = re.compile(r'<textarea class="l-composer-input"[^>]*\sdisabled')


def test_panel_without_llm_keeps_gaps_and_thread(client: TestClient) -> None:
    sid = open_session("question:Q-003")
    say(sid, "user", "text", "прошлая реплика", at=datetime.now(UTC))
    cfg = deps.get_config()
    cfg.llm_adapter, cfg.api_key = "openai_compat", ""
    html = _panel(client, "Q-003")
    assert "question.no_owner" in html  # карточка пробелов
    assert "прошлая реплика" in html  # лента
    assert _DISABLED_TEXTAREA.search(html)
    assert 'type="submit" disabled' in html
    assert "LLM не настроен на узле" in html


def test_panel_budget_exhausted_shows_reset_time(client: TestClient) -> None:
    from tests.api.test_web_assist_proposals import _propose

    aid = _propose()
    with_db(
        lambda s, pid: policy.policy_set(
            s, pid, caller=LOCAL, tokens_per_day=10_000, cfg=Config.load()
        )
    )
    with_db(
        lambda s, pid: llm_spend.record(
            s, pid, bucket="assist", actor="human:bob", tokens_in=10_000, tokens_out=0
        )
    )
    html = _panel(client)
    assert _DISABLED_TEXTAREA.search(html)
    resets = (llm_spend.utc_day() + timedelta(days=1)).isoformat()
    assert f"Лимит проекта исчерпан, сброс в {resets} 00:00 UTC" in html
    assert "l-assist-action" not in html  # быстрые действия скрыты
    apply = f'action="/p/demo/assist/AS-001/proposals/{aid}/apply"'
    assert apply in html
    button = html.split(apply, 1)[1].split("</button>", 1)[0]
    assert "disabled" not in button  # уже созданное предложение применить можно


def _section_add(heading: str) -> dict[str, Any]:
    return {
        "op": "section_add",
        "args": {"doc_key": "empty-doc", "heading": heading, "body": f"Тело раздела {heading}."},
        "rationale": "Документу не хватает раздела",
        "basis": ["E1"],
    }


def test_expand_action_creates_section_add_proposals(client: TestClient) -> None:
    """ASI-062: «Развернуть документ» — ход generate; секции пишет только применение."""

    def corpus(s: Any, pid: int) -> None:
        doc_service.create(
            s, project_id=pid, doc_key="empty-doc", type=DocumentType.GUIDE,
            status=DocumentStatus.DRAFT, title="Empty", author="human:a", preamble="О чём он.",
        )  # fmt: skip

    def sections() -> int:
        return len(
            with_db(
                lambda s, pid: doc_service.get_sections(
                    s, doc_service.get(s, pid, "empty-doc").row_id, project_id=pid
                )
            )
        )

    with_db(corpus)
    _set_level(AssistAccessLevel.DRAFT)
    propose = {
        "action": "propose",
        "proposals": [_section_add("Назначение"), _section_add("Устройство")],
        "answer": [{"text": "Предлагаю два раздела [E1].", "cites": ["E1"]}],
    }
    data = {"kind": "document", "ref": "empty-doc", "mode": "generate", "action": "expand",
            "intent": "про экспорт"}  # fmt: skip
    with scripted_registered(script(READY, propose)):
        r = client.post("/p/demo/assist/turn", data=data, headers=HX)
        assert r.status_code == 200, r.text
        _wait_idle()
    expand = next(a for a in LENSES["document"].actions if a.name == "expand")
    text = with_db(
        lambda s, _pid: s.scalars(
            select(AssistMessageModel.body).where(AssistMessageModel.role == "user")
        ).one()
    )
    assert text == f"{expand.text}\nНамерение: про экспорт"
    ops = with_db(lambda s, _pid: [a.payload_json["op"] for a in s.scalars(select(ApprovalModel))])
    assert ops == ["section_add", "section_add"]
    assert sections() == 0


def test_apply_comments_action_creates_section_patch(client: TestClient) -> None:
    """ASI-063: «Применить комментарии» — предложение section_patch с comment_ids."""

    def corpus(s: Any, pid: int) -> int:
        doc = doc_service.create(
            s, project_id=pid, doc_key="guide", type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE, title="Guide", author="human:a", owner="human:a",
        )  # fmt: skip
        doc_service.add_section(
            s, project_id=pid, document_id=doc.row_id, anchor="formats", heading="Форматы",
            level=2, position=0, body="CSV.", author="human:a",
        )  # fmt: skip
        return comment_service.create(
            s, project_id=pid, document_id=doc.row_id, body="Добавить JSON", anchor="formats"
        ).row_id

    def state() -> tuple[str, list[str]]:
        def read(s: Any, pid: int) -> tuple[str, list[str]]:
            doc = doc_service.get(s, pid, "guide")
            body = doc_service.get_sections(s, doc.row_id, project_id=pid)[0].body
            return body, [
                c.status for c in comment_service.list_for_document(s, doc.row_id, project_id=pid)
            ]

        return with_db(read)  # type: ignore[no-any-return]

    cid = with_db(corpus)
    _set_level(AssistAccessLevel.DRAFT)
    patch = {
        "op": "section_patch",
        "args": {"doc_key": "guide", "anchor": "formats", "new_body": "CSV и JSON.",
                 "comment_ids": [cid]},
        "rationale": "Комментарий просит JSON",
        "basis": ["E1"],
    }  # fmt: skip
    propose = {
        "action": "propose",
        "proposals": [patch],
        "answer": [{"text": "Учёл комментарий [E1].", "cites": ["E1"]}],
    }
    data = {"kind": "document", "ref": "guide", "mode": "generate", "action": "apply_comments"}
    with scripted_registered(script(READY, propose)):
        r = client.post("/p/demo/assist/turn", data=data, headers=HX)
        assert r.status_code == 200, r.text
        _wait_idle()
    payloads = with_db(lambda s, _pid: [a.payload_json for a in s.scalars(select(ApprovalModel))])
    assert [(p["op"], p["args"].get("comment_ids")) for p in payloads] == [("section_patch", [cid])]
    assert state() == ("CSV.", ["open"])
    feed = client.get("/p/demo/assist/AS-001/messages", params={"after": 0}, headers=HX).text
    assert "закроет комментарии: 1" in feed


def test_unknown_quick_action_is_400(client: TestClient) -> None:
    with scripted_registered(script(READ, READY, ANSWER)):
        r = _post_turn(client, action="nope")
        _wait_idle()
    assert r.status_code == 400, r.text
    assert _count(AssistTurnModel) == 0


def test_level_change_to_off_cancels_active_turn_ui(client: TestClient) -> None:
    _queued_turn("human:web")
    live = client.get("/p/demo/assist/AS-001/messages", params={"after": 0}, headers=HX)
    assert live.status_code == 200 and "every 2s" in live.text  # ход активен, опрос идёт
    r = client.post("/p/demo/settings/assist", data={"access_level": "off"})
    assert r.status_code == 303, r.text
    assert with_db(lambda s, _pid: s.scalars(select(AssistTurnModel)).one().cancel_requested)
    r = client.get("/p/demo/assist/AS-001/messages", params={"after": 0}, headers=HX)
    assert r.status_code == 404
    assert r.headers.get("HX-Reswap") == "none"
    assert '<div id="assist-dock" hx-swap-oob="true"></div>' in r.text
    assert "hx-trigger" not in r.text  # нового #assist-live с опросом нет
