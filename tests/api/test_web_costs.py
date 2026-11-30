"""ASI-061: блок «Суточный расход» — корзины llm_spend на странице расходов проекта."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from cod_doc.api.server import app
from cod_doc.services import llm_spend
from tests._assist_mcp import assist_demo, with_db  # noqa: F401

if TYPE_CHECKING:
    from collections.abc import Iterator

URL = "/p/demo/costs"


@pytest.fixture
def client(assist_demo: None) -> Iterator[TestClient]:  # noqa: F811
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _spend(bucket: str, actor: str, tokens_in: int, tokens_out: int, *, days_ago: int = 0) -> None:
    now = datetime.now(UTC) - timedelta(days=days_ago)
    with_db(
        lambda s, pid: llm_spend.record(
            s,
            pid,
            bucket=bucket,
            actor=actor,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            now=now,
        )
    )


def test_costs_page_shows_spend_buckets(client: TestClient) -> None:
    today = llm_spend.utc_day()
    yesterday = today - timedelta(days=1)
    _spend("assist", "human:alice", 1000, 200)
    _spend("assist", "member:bob", 300, 0)
    _spend("assist", "human:alice", 50, 5, days_ago=1)
    _spend("curator", "agent:curator", 7000, 700, days_ago=1)
    r = client.get(URL)
    assert r.status_code == 200, r.text
    page: Any = r.text
    assert "Суточный расход" in page
    assert f'data-spend="{today}/assist"' in page
    assert f'data-spend="{yesterday}/assist"' in page
    assert f'data-spend="{yesterday}/curator"' in page
    assert f'data-spend="{today}/curator"' not in page
    assert "1,500" in page  # сегодня assist: 1000+200+300
    assert "7,700" in page  # вчера curator
    left = 2_000_000 - 1_500
    assert f'data-left-today="{left}"' in page  # остаток лимита проекта (значение узла)
    assert 'data-actor="human:alice"' in page and 'data-actor="member:bob"' in page


def test_costs_page_without_spend_table_rows(client: TestClient) -> None:
    r = client.get(URL)
    assert r.status_code == 200, r.text
    assert "Суточный расход" in r.text
    assert "Расхода за 14 дней нет" in r.text


def test_costs_page_on_db_before_0059(client: TestClient) -> None:
    with_db(lambda s, _pid: s.execute(text("DROP TABLE llm_spend")))
    r = client.get(URL)
    assert r.status_code == 200, r.text
    assert "Суточный расход" not in r.text
