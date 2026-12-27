"""ASI-026: итоги закрытых сессий ассистента в FTS-индексе (RFC 37 §12.5)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, text

import tests.services.test_assist_turn_start as base
from cod_doc.config import Config
from cod_doc.domain.entities import AssistAccessLevel as L
from cod_doc.infra.models import AssistSessionModel
from cod_doc.services import llm_privacy, search_service
from cod_doc.services.assist_service import close, policy, sessions
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service import read_tools as rt
from cod_doc.services.assist_service.lenses import TargetRef, resolve_target
from cod_doc.services.assist_service.policy import Caller
from tests.services.test_assist_turn_start import NOW, Q1, WRITER, _cfg

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

factory, pid, s = base.factory, base.pid, base.s


def _index_rows(s: Session, pid: ProjectId) -> list[tuple[str, str]]:
    return [
        (r.kind, r.ref)
        for r in s.execute(
            text("SELECT kind, ref FROM db_search_idx WHERE project_id = :p AND kind = 'assist'"),
            {"p": pid},
        )
    ]


def _closed(s: Session, pid: ProjectId) -> None:
    sessions.open(s, pid, target=Q1, caller=WRITER, cfg=_cfg(), now=NOW)
    close(s, pid, "AS-001", caller=WRITER, cfg=_cfg(), summary="ротация ключей решена через KMS")


def test_closed_session_summary_is_searchable(s: Session, pid: ProjectId) -> None:
    _closed(s, pid)
    found = search_service.search(s, project_id=pid, query="ротация", scope="assist")
    (hit,) = found["by_kind"]["assist"]
    assert (hit["ref"], hit["title"]) == ("AS-001", "Q-001")


def test_summary_hits_never_reach_the_model(s: Session, pid: ProjectId) -> None:
    """ASI-089: итог сессии — повтор текста модели; поиск ассистента его не отдаёт вовсе.

    ``assist:`` — не вид ``llm_privacy``: ``is_ignored`` закрывает его (fail-closed), и хит
    отбрасывают и пакет линзы project, и read-тул ``ctx_search``.
    """
    _closed(s, pid)
    found = search_service.search(s, project_id=pid, query="ротация")
    assert [h["ref"] for h in found["by_kind"]["assist"]] == ["AS-001"]  # предусловие
    pol = llm_privacy.load_policy(None)
    res = rt.call(
        rt.ReadContext(s, pid, pol, 400), "ctx_search", {"query": "ротация"},
        allowed=("ctx_search",),
    )  # fmt: skip
    assert "KMS" not in res.text and "AS-001" not in res.text and res.refused_count == 1
    target = TargetRef("project", "")
    lens, info = resolve_target(s, pid, target)
    packet = lc.build(
        s, pid, lens, info, target, chips=(), policy=pol, budget=lc.ContextBudget(10_000),
        utterance="ротация",
    )  # fmt: skip
    assert "KMS" not in lc.render(packet)


def test_reindex_all_keeps_assist_rows(s: Session, pid: ProjectId) -> None:
    _closed(s, pid)
    counts = search_service.reindex_all(s, pid)
    assert counts["assist"] == 1
    assert _index_rows(s, pid) == [("assist", "AS-001")]
    found = search_service.search(s, project_id=pid, query="KMS", scope="assist")
    assert [h["ref"] for h in found["by_kind"]["assist"]] == ["AS-001"]


def test_open_session_and_raw_messages_not_indexed(s: Session, pid: ProjectId) -> None:
    sessions.open(s, pid, target=Q1, caller=WRITER, cfg=_cfg(), now=NOW)
    base._start(s, pid, "уникальноеслово", session_id="AS-001")
    assert search_service.reindex_all(s, pid)["assist"] == 0
    assert _index_rows(s, pid) == []
    found = search_service.search(s, project_id=pid, query="уникальноеслово")
    assert found["total"] == 0


ADMIN = Caller("human:root", None, frozenset())


def _hits(s: Session, pid: ProjectId, **kw: Any) -> list[str]:
    found = search_service.search(s, project_id=pid, query="ротация", **kw)
    return [h["ref"] for h in found["by_kind"].get("assist", [])]


def test_off_level_hides_summaries_and_read_restores_them(s: Session, pid: ProjectId) -> None:
    _closed(s, pid)
    assert _hits(s, pid) == ["AS-001"]
    policy.policy_set(s, pid, caller=ADMIN, access_level=L.OFF, cfg=_cfg())
    assert _hits(s, pid) == []
    assert _hits(s, pid, scope="assist") == []
    assert _index_rows(s, pid) == []
    policy.policy_set(s, pid, caller=ADMIN, access_level=L.READ, cfg=_cfg())
    assert _hits(s, pid) == ["AS-001"]
    assert _hits(s, pid, scope="assist") == ["AS-001"]


def test_off_level_skips_indexing_and_reindex_all(s: Session, pid: ProjectId) -> None:
    _closed(s, pid)
    policy.policy_set(s, pid, caller=ADMIN, access_level=L.OFF, cfg=_cfg())
    row = s.scalars(select(AssistSessionModel)).one()
    search_service.index_assist_session(s, row)
    assert _index_rows(s, pid) == []
    assert search_service.reindex_all(s, pid)["assist"] == 0
    assert _index_rows(s, pid) == []


def test_node_ceiling_off_hides_summaries_despite_read_row(s: Session, pid: ProjectId) -> None:
    _closed(s, pid)
    assert _index_rows(s, pid) == [("assist", "AS-001")]
    ceiling = _cfg()
    ceiling.assist.max_access_level = "off"  # строка проекта read, потолок узла off
    level = policy.policy_get(s, pid, cfg=ceiling).effective_level
    assert level is L.OFF
    row = s.scalars(select(AssistSessionModel)).one()
    search_service.index_assist_session(s, row, assist_level=level)
    assert _index_rows(s, pid) == []
    assert search_service.reindex_all(s, pid, assist_level=level)["assist"] == 0
    assert _index_rows(s, pid) == []
    assert search_service.reindex_all(s, pid)["assist"] == 1  # без параметра — только строка


@pytest.mark.parametrize(("ceiling", "indexed"), [("off", 0), ("draft", 1)])
def test_ensure_index_respects_node_ceiling(
    s: Session, pid: ProjectId, ceiling: str, indexed: int
) -> None:
    """Ленивая перестройка пустого индекса видит потолок узла, а не только строку проекта."""
    _closed(s, pid)
    s.execute(text("DELETE FROM db_search_idx WHERE project_id = :p"), {"p": pid})
    node = Config()
    node.assist.max_access_level = ceiling  # type: ignore[assignment]
    node.save()

    meta = search_service.ensure_index(s, pid)

    assert (meta["reindexed"], meta["by_kind"]["assist"]) == (True, indexed)
    assert len(_index_rows(s, pid)) == indexed
