"""ASI-057, ASI-060 (RFC 37 §10, §16.6): при ``access_level=off`` ассистента в вебе нет."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from fastapi.testclient import TestClient

from cod_doc.api import deps
from cod_doc.api.server import app
from cod_doc.api.web import assist_ui as aui
from cod_doc.cli.cmd_audit import _iter_route_entries
from cod_doc.config import Config
from cod_doc.domain.entities import AssistAccessLevel, DocumentStatus, DocumentType
from cod_doc.services import doc_service
from cod_doc.services.assist_service import policy
from tests._assist_mcp import (  # noqa: F401
    LOCAL,
    assist_demo,
    close_session,
    closed_assist_session,
    open_session,
    with_db,
)
from tests.api.test_web_assist_proposals import _propose

if TYPE_CHECKING:
    from cod_doc.domain.ids import ProjectId

MARKERS = ('id="thread"', "Черновик ассистента")
DOCK_MARKERS = (
    "assist-dock",
    "assist-open",
    "cod_doc_assist.js",
    "data-assist-kind",
    "/p/demo/assist/",
)
_PARAM = re.compile(r"\{(\w+)(?::[^}]*)?\}")


def _create_guide(s: Any, pid: ProjectId) -> None:
    doc_service.create(
        s,
        project_id=pid,
        doc_key="guide",
        type=DocumentType.GUIDE,
        status=DocumentStatus.DRAFT,
        title="Guide",
        author="human:a",
    )


def _off() -> None:
    with_db(
        lambda s, pid: policy.policy_set(
            s, pid, caller=LOCAL, access_level=AssistAccessLevel.OFF, cfg=Config.load()
        )
    )
    aui.assist_ui_invalidate("demo")


def test_subject_pages_hide_assist_blocks(assist_demo: None) -> None:  # noqa: F811
    with_db(_create_guide)
    close_session(open_session("document:guide"), "итог по документу")
    _propose("adr_create", {"title": "ADR", "context": "Контекст."}, ref="question:Q-001")

    def pages(client: TestClient) -> tuple[str, str]:
        q = client.get("/p/demo/questions/Q-001")
        d = client.get("/p/demo/docs/guide")
        assert q.status_code == 200 and d.status_code == 200
        return q.text, d.text

    with TestClient(app, follow_redirects=False) as client:
        question, doc = pages(client)
        assert all(m in question for m in MARKERS)  # вставки есть, пока ассистент включён
        assert 'id="assist-sessions"' in doc
        _off()
        question, doc = pages(client)
        assert not any(m in question for m in MARKERS)
        assert 'id="assist-sessions"' not in doc


def _assist_routes() -> list[tuple[str, str]]:
    """Маршруты ассистента из реестра приложения: новый маршрут попадает сюда сам."""
    found = [
        (method, path)
        for path, methods in _iter_route_entries(app.routes)  # разворачивает include_router
        if path == "/p/{slug}/assist" or path.startswith("/p/{slug}/assist/")
        for method in methods
    ]
    assert len(found) >= 15, found
    return found


def test_all_assist_routes_404_when_off(assist_demo: None) -> None:  # noqa: F811
    aid = _propose()  # настоящие sid и approval_id: 404 не из-за несуществующего объекта
    sid = "AS-001"
    values = {"slug": "demo", "sid": sid, "approval_id": aid, "turn_no": "1"}
    query = {"kind": "question", "ref": "Q-001"}
    with TestClient(app, follow_redirects=False) as client:
        hx = {"HX-Request": "true"}
        assert client.get(f"/p/demo/assist/{sid}/proposals/{aid}", headers=hx).status_code == 200
        _off()
        for method, path in _assist_routes():
            url = _PARAM.sub(lambda m: values[m[1]], path)
            r = client.request(method, url, params=query)
            assert r.status_code == 404, (method, path, r.status_code)
            r = client.request(method, url, params=query, headers=hx)
            assert r.status_code == 404, (method, path, r.status_code)
            assert r.headers.get("HX-Reswap") == "none"
            assert '<div id="assist-dock" hx-swap-oob="true"></div>' in r.text
        assert client.get("/p/demo/settings/assist").status_code == 200


def test_pages_have_no_assist_markup_when_off(assist_demo: None) -> None:  # noqa: F811
    with_db(_create_guide)
    _propose()
    pages = ("/p/demo/questions/Q-001", "/p/demo/docs/guide", "/p/demo", "/p/demo/proposals")
    with TestClient(app, follow_redirects=False) as client:
        assert "/p/demo/assist/" in client.get("/p/demo/proposals").text
        _off()
        for url in pages:
            r = client.get(url)
            assert r.status_code == 200, url
            assert [m for m in DOCK_MARKERS if m in r.text] == [], url


def test_palette_and_search_hide_assist_when_off(assist_demo: None) -> None:  # noqa: F811
    with_db(closed_assist_session)
    with TestClient(app, follow_redirects=False) as client:
        assert client.post("/p/demo/search/reindex").status_code == 303
        # Потолок узла off без переиндексации: хит assist ещё в индексе.
        deps.get_config().assist.max_access_level = "off"
        aui.assist_ui_invalidate("demo")
        palette = client.get("/palette", params={"project": "demo", "q": "ассист"}).text
        assert "/p/demo/assist" not in palette
        page = client.get("/p/demo/search", params={"q": "KMS"}).text
        assert "AS-001" in page  # хит есть
        assert 'href="/p/demo/assist/' not in page  # но без ссылки
