"""ASI-053 (RFC 37 §16.3): контракт `cod_doc_assist.js`, пункт палитры, выделение и
приложенное до первого хода. Поведение в браузере — пункт `ui-verify` карточки."""

from __future__ import annotations

import re
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from cod_doc.api.server import app
from cod_doc.api.web import assist_ui as aui
from cod_doc.config import Config
from cod_doc.domain.entities import AssistAccessLevel, DocumentStatus, DocumentType
from cod_doc.infra.models import AssistSessionModel
from cod_doc.services import doc_service
from cod_doc.services.assist_service import policy
from tests._ask_cli import ANSWER, READ, READY
from tests._assist_mcp import LOCAL, assist_demo, with_db  # noqa: F401
from tests._scripted_adapter import ScriptedAdapter, json_action, scripted_registered
from tests.api.test_web_assist import _gate, _wait_idle

if TYPE_CHECKING:
    from collections.abc import Iterator

    from cod_doc.domain.ids import ProjectId

JS_DIR = Path(__file__).resolve().parents[2] / "cod_doc" / "static"
JS = (JS_DIR / "cod_doc_assist.js").read_text(encoding="utf-8")
HX = {"HX-Request": "true"}


@pytest.fixture
def client(assist_demo: None) -> Iterator[TestClient]:  # noqa: F811
    def corpus(s: Any, pid: ProjectId) -> None:
        doc_service.create(
            s, project_id=pid, doc_key="guide", type=DocumentType.GUIDE,
            status=DocumentStatus.DRAFT, title="Guide", author="human:a",
        )  # fmt: skip

    with_db(corpus)
    with TestClient(app, follow_redirects=False) as c:
        yield c


def test_script_declares_contract() -> None:
    assert "ev.code === 'KeyJ'" in JS
    assert "assistKind" in JS  # data-assist-kind через dataset
    assert "data-anchor" in JS
    assert "/assist/panel" in JS
    assert "codDocAssistOpen" in JS
    assert "sessionStorage" in JS
    assert "form[data-assist-open]" in JS  # кнопка хода на странице предмета (ASI-062)
    # ASI-067: панель в шторке peek; Esc в ней не доходит до cancel диалога
    assert "peek-assist-dock" in JS
    assert "#peek-body .peek-doc[data-assist-kind]" in JS
    assert "stopPropagation" in JS
    assert "button[data-assist-kind]" in JS  # кнопка у заголовка секции
    assert "kind: 'section'" in JS  # выделение — линза section
    assert "filters: location.search.slice(1)" in JS  # фильтры экрана линзы project
    assert "eval(" not in JS
    # HTML из данных страницы не собирается: innerHTML не присваивается вовсе
    assert not re.search(r"innerHTML\s*[+]?=", JS)


def test_palette_offers_assistant_entry(client: TestClient) -> None:
    r = client.get("/palette", params={"project": "demo", "q": ""})
    assert r.status_code == 200, r.text
    assert 'href="/p/demo/assist/new"' in r.text
    assert "Ассистент" in r.text

    with_db(
        lambda s, pid: policy.policy_set(
            s, pid, caller=LOCAL, access_level=AssistAccessLevel.OFF, cfg=Config.load()
        )
    )
    aui.assist_ui_invalidate("demo")
    r = client.get("/palette", params={"project": "demo", "q": ""})
    assert r.status_code == 200, r.text
    assert "/p/demo/assist/new" not in r.text


def test_panel_carries_selection_escaped(client: TestClient) -> None:
    hostile = '<img src=x onerror=alert(1)>"' + "я" * 3000
    params = {"kind": "document", "ref": "guide", "anchor": "intro", "selection": hostile}
    r = client.get("/p/demo/assist/panel", params=params, headers=HX)
    assert r.status_code == 200, r.text
    assert "<img src=x" not in r.text
    assert "&lt;img src=x onerror=alert(1)&gt;&#34;" in r.text
    assert 'name="anchor" value="intro"' in r.text
    assert "guide#intro" in r.text  # чип предмета — секция
    quoted = re.search(r'name="selection" value="([^"]*)"', r.text)
    assert quoted is not None
    assert len(quoted.group(1).replace("&lt;", "<").replace("&gt;", ">")) < 2100  # обрезано


def test_first_turn_attaches_context(client: TestClient) -> None:
    release = threading.Event()
    adapter = ScriptedAdapter([_gate(release, READ), json_action(READY), json_action(ANSWER)])
    with scripted_registered(adapter):
        data = {
            "kind": "question", "ref": "Q-001", "mode": "discuss", "text": "что решено?",
            "context": "document:guide",
        }  # fmt: skip
        r = client.post("/p/demo/assist/turn", data=data, headers=HX)
        assert r.status_code == 200, r.text
        release.set()
        _wait_idle()
    chips = with_db(lambda s, _pid: s.scalars(select(AssistSessionModel.context_json)).one())
    assert "document:guide" in [c["ref"] for c in chips]


def test_live_indicator_cannot_stick() -> None:
    """Пропущенный turn_done (пришёл до вставки #assist-live, обрыв WS) не оставляет
    «идёт ход» навсегда: страховочный опрос без условия и перезапрос после вставки/переподключения."""
    from types import SimpleNamespace

    from cod_doc.api.web.templates_env import templates

    active = SimpleNamespace(turn_no=2, requested_by="human:web", cancel_requested=False)
    html = templates.env.get_template("_frag/assist_live.html").render(
        slug="demo", sid="AS-001", active=active, last_seq=5, steps=False, notice=None
    )
    trigger = re.search(r'hx-trigger="([^"]*)"', html)
    assert trigger is not None
    assert re.search(r"every 10s\s*(?:,|$)", trigger.group(1)), trigger.group(1)
    ws = (JS_DIR / "cod_doc_ws.js").read_text(encoding="utf-8")
    assert "'assist:resync'" in ws  # переподключение
    assert "'assist:resync'" in JS and "verb === 'post'" in JS  # перезапрос после ответа хода


def test_ws_bridge_declares_assist_branch() -> None:
    ws = (JS_DIR / "cod_doc_ws.js").read_text(encoding="utf-8")
    assert "window.codDocWs" in ws
    assert "startsWith('assist.')" in ws
    assert "htmx.trigger(document.body, 'assist:refresh'" in ws
    assert "'assist:refresh'" in JS  # панель слушает то же событие
    assert not re.search(r"innerHTML\s*[+]?=", ws)


def test_bottom_sheet_is_modal() -> None:
    """ASI-084: ниже 900 px панель — нижняя шторка; страница под ней вне Tab-порядка
    (inert на topbar и main), снимается при закрытии и при расширении окна."""
    css = (JS_DIR / "css" / "_ledger.css").read_text(encoding="utf-8")
    query = re.search(r"@media \((max-width: \d+px)\) \{\s*\.l-side-panel \{", css)
    assert query is not None
    assert f"matchMedia('({query.group(1)})')" in JS  # та же граница, что у шторки в CSS
    assert "header.topbar" in JS and "main.content" in JS
    assert ".inert = " in JS
    assert "sheet.addEventListener('change', syncSheet)" in JS
    close = JS[JS.index("function close()") :]
    close = close[: close.index("\n  }\n")]
    assert close.index("syncSheet()") < close.index("opener.focus()")  # фокус — в живую страницу


def test_busy_turn_keeps_composer_text(client: TestClient) -> None:
    """ASI-085: ответ «занято» (200 + X-Assist-State) хода не создал — реплика остаётся."""
    r = client.get("/p/demo/assist/panel", params={"kind": "question", "ref": "Q-001"}, headers=HX)
    assert r.status_code == 200, r.text
    handler = re.search(r'hx-on::after-request="([^"]*)"', r.text)
    assert handler is not None
    assert "getResponseHeader(&#39;X-Assist-State&#39;)" in handler.group(1), handler.group(1)


def test_panel_tab_order_follows_layout(client: TestClient) -> None:
    """ASI-086: порядок Tab = порядок DOM = вёрстка: закрыть → чипы → инструменты →
    пробелы → лента → композер (поле → режим → «Отправить»). Режим — часть композера:
    Cmd/Ctrl+J ставит фокус в поле, режим в одном Tab от него."""
    r = client.get("/p/demo/assist/panel", params={"kind": "question", "ref": "Q-001"}, headers=HX)
    assert r.status_code == 200, r.text
    assert "tabindex" not in r.text  # порядок задаёт только DOM
    marks = [
        "data-side-panel-close", 'id="assist-chips"', "l-assist-tools", "l-assist-gaps",
        'id="assist-thread"', "<textarea", 'name="mode"', 'type="submit">Отправить',
    ]  # fmt: skip
    # Ищем по порядку: у быстрых действий и «Разобрать» тоже есть скрытое поле mode,
    # поэтому каждую метку ищем после предыдущей и отдельно сверяем, что радио режима
    # и «Отправить» — внутри композера, а не первые вхождения на странице.
    at, pos = [], 0
    for m in marks:
        pos = r.text.find(m, pos)
        at.append(pos)
        pos = max(pos, 0)
    radio = r.text.find('type="radio" name="mode"')
    assert r.text.find("<textarea") < radio < r.text.find('type="submit">Отправить'), radio
    assert -1 not in at, dict(zip(marks, at, strict=True))
    assert at == sorted(at), dict(zip(marks, at, strict=True))


def test_event_during_live_request_is_not_lost() -> None:
    """ASI-087: событие хода, пришедшее, пока запрос #assist-live в полёте, htmx ставит в
    очередь старого элемента и выбрасывает после outerHTML-замены (элемент вне DOM).
    Мгновенный ход иначе оставлял «идёт ход» до страховочного опроса every 10s."""
    listener = JS[JS.index("addEventListener('assist:refresh'") :]
    listener = listener[: listener.index("\n  });\n")]
    assert "live.classList.contains('htmx-request')" in listener
    settle = JS[JS.index("function recheckLive()") :]
    settle = settle[settle.index("'htmx:afterSettle'") :]
    settle = settle[: settle.index("\n  });\n")]
    assert "missed" in settle and "recheckLive()" in settle


def test_first_turn_event_during_panel_reload_is_not_lost() -> None:
    """ASI-087: у панели без сессии turn_started перезагружает панель целиком; turn_done,
    пришедший до вставки (sid ещё пуст), запоминается, и вставка панели перезапрашивает
    ленту — иначе первый ход новой сессии держал «идёт ход» до опроса every 10s."""
    listener = JS[JS.index("addEventListener('assist:refresh'") :]
    listener = listener[: listener.index("\n  });\n")]
    assert "else if (reloadPending) missed = true;" in listener
    settle = JS[JS.index("function recheckLive()") :]
    settle = settle[settle.index("'htmx:afterSettle'") :]
    settle = settle[: settle.index("\n  });\n")]
    assert "reloadPending && ev.target.id === 'assist-dock'" in settle
