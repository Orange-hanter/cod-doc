"""ASI-057 (RFC 37 §10, §16.6): при ``access_level=off`` страницы предметов без вставок ассистента."""

from __future__ import annotations

from typing import Any

from fastapi.testclient import TestClient

from cod_doc.api.server import app
from cod_doc.api.web import assist_ui as aui
from cod_doc.config import Config
from cod_doc.domain.entities import AssistAccessLevel, DocumentStatus, DocumentType
from cod_doc.services import doc_service
from cod_doc.services.assist_service import policy
from tests._assist_mcp import LOCAL, assist_demo, close_session, open_session, with_db  # noqa: F401
from tests.api.test_web_assist_proposals import _propose

MARKERS = ('id="thread"', "Черновик ассистента")


def test_subject_pages_hide_assist_blocks(assist_demo: None) -> None:  # noqa: F811
    with_db(
        lambda s, pid: doc_service.create(
            s,
            project_id=pid,
            doc_key="guide",
            type=DocumentType.GUIDE,
            status=DocumentStatus.DRAFT,
            title="Guide",
            author="human:a",
        )
    )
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

        def off(s: Any, pid: int) -> None:
            policy.policy_set(
                s, pid, caller=LOCAL, access_level=AssistAccessLevel.OFF, cfg=Config.load()
            )

        with_db(off)
        aui.assist_ui_invalidate("demo")
        question, doc = pages(client)
        assert not any(m in question for m in MARKERS)
        assert 'id="assist-sessions"' not in doc
