"""ASI-026: веб-кнопка «Перестроить индекс» видит потолок узла ассистента."""

from __future__ import annotations

import pytest
from sqlalchemy import text

import cod_doc.api.deps as deps
from cod_doc.infra.db import transactional
from tests._assist_mcp import closed_assist_session
from tests.api.test_web_proposals import SLUG, _pid, stand  # noqa: F401


@pytest.mark.parametrize(("ceiling", "indexed"), [("off", 0), ("draft", 1)])
def test_reindex_respects_assist_node_ceiling(stand, ceiling: str, indexed: int) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    client, factory = stand
    deps.get_config().assist.max_access_level = ceiling
    with transactional(factory) as session:
        closed_assist_session(session, _pid(session))

    r = client.post(f"/p/{SLUG}/search/reindex", follow_redirects=False)

    assert r.status_code == 303, r.text
    with transactional(factory, commit=False) as session:
        rows = session.execute(
            text("SELECT count(*) FROM db_search_idx WHERE kind = 'assist'")
        ).scalar()
    assert rows == indexed
