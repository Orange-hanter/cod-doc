"""ASI-026: итоги закрытых сессий ассистента в FTS-индексе (RFC 37 §12.5)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import text

import tests.services.test_assist_turn_start as base
from cod_doc.services import search_service
from cod_doc.services.assist_service import close, sessions
from tests.services.test_assist_turn_start import NOW, Q1, WRITER, _cfg

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

factory, pid, s = base.factory, base.pid, base.s


def _index_rows(s: Session, pid: int) -> list[tuple[str, str]]:
    return [
        (r.kind, r.ref)
        for r in s.execute(
            text("SELECT kind, ref FROM db_search_idx WHERE project_id = :p AND kind = 'assist'"),
            {"p": pid},
        )
    ]


def _closed(s: Session, pid: int) -> None:
    sessions.open(s, pid, target=Q1, caller=WRITER, cfg=_cfg(), now=NOW)
    close(s, pid, "AS-001", caller=WRITER, cfg=_cfg(), summary="ротация ключей решена через KMS")


def test_closed_session_summary_is_searchable(s: Session, pid: int) -> None:
    _closed(s, pid)
    found = search_service.search(s, project_id=pid, query="ротация", scope="assist")
    (hit,) = found["by_kind"]["assist"]
    assert (hit["ref"], hit["title"]) == ("AS-001", "Q-001")


def test_reindex_all_keeps_assist_rows(s: Session, pid: int) -> None:
    _closed(s, pid)
    counts = search_service.reindex_all(s, pid)
    assert counts["assist"] == 1
    assert _index_rows(s, pid) == [("assist", "AS-001")]
    found = search_service.search(s, project_id=pid, query="KMS", scope="assist")
    assert [h["ref"] for h in found["by_kind"]["assist"]] == ["AS-001"]


def test_open_session_and_raw_messages_not_indexed(s: Session, pid: int) -> None:
    sessions.open(s, pid, target=Q1, caller=WRITER, cfg=_cfg(), now=NOW)
    base._start(s, pid, "уникальноеслово", session_id="AS-001")
    assert search_service.reindex_all(s, pid)["assist"] == 0
    assert _index_rows(s, pid) == []
    found = search_service.search(s, project_id=pid, query="уникальноеслово")
    assert found["total"] == 0
