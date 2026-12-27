"""ASI-063: открытые комментарии документа — в пакете линзы ``document`` (RFC 37 §16.6)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import DocumentStatus, DocumentType
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import comment_service, doc_service, llm_privacy
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service.lenses import TargetRef, resolve_target

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:test"
POLICY = llm_privacy.load_policy(None)
BIG = lc.ContextBudget(50_000)


@pytest.fixture
def doc(engine_with_schema: Any) -> Iterator[tuple[Session, int, int, int]]:
    """Документ ``d/one`` с секцией ``intro``: (session, project_id, document_id, section_id)."""
    with transactional(make_session_factory(engine_with_schema)) as s:
        p = ProjectModel(slug="p", title="P", root_path="/nonexistent-root", config_json={})
        s.add(p)
        s.flush()
        d = doc_service.create(
            s, project_id=p.row_id, doc_key="d/one", title="One", type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE, author=AUTHOR, owner=AUTHOR, reindex=False,
        )  # fmt: skip
        assert d.row_id is not None
        sec = doc_service.add_section(
            s, project_id=p.row_id, document_id=d.row_id, anchor="intro", heading="Intro",
            level=2, position=0, body="Вводный текст.", author=AUTHOR,
        )  # fmt: skip
        assert sec.row_id is not None
        yield s, p.row_id, d.row_id, sec.row_id


def _comment(s: Session, pid: ProjectId, did: int, body: str, section: int | None = None) -> int:
    return comment_service.create(
        s, project_id=pid, document_id=did, body=body, author=AUTHOR, section_id=section,
        quote="Вводный" if section else None,
    ).row_id  # fmt: skip


def _comments(s: Session, pid: ProjectId) -> dict[str, str]:
    lens, info = resolve_target(s, pid, TargetRef("document", "d/one"))
    target = TargetRef("document", "d/one")
    packet = lc.build(s, pid, lens, info, target, chips=(), policy=POLICY, budget=BIG)
    return {str(i.ref): i.body for i in packet.items if str(i.ref).startswith("comment:")}


def test_open_comments_are_in_context(doc: tuple[Session, ProjectId, int, int]) -> None:
    s, pid, did, sid = doc
    c1 = _comment(s, pid, did, "Добавить пример", section=sid)
    c2 = _comment(s, pid, did, "Нужен глоссарий")
    closed = _comment(s, pid, did, "Уже поправлено", section=sid)
    comment_service.update_status(s, project_id=pid, comment_id=closed, new_status="resolved")

    got = _comments(s, pid)

    assert set(got) == {f"comment:{c1}", f"comment:{c2}"}
    assert f"#{c1}" in got[f"comment:{c1}"]
    assert "[секция intro]" in got[f"comment:{c1}"]
    assert "Вводный" in got[f"comment:{c1}"] and "Добавить пример" in got[f"comment:{c1}"]
    assert "Нужен глоссарий" in got[f"comment:{c2}"]


def test_open_comments_are_capped_by_count(doc: tuple[Session, ProjectId, int, int]) -> None:
    s, pid, did, sid = doc
    for i in range(lc.COMMENTS_MAX + 5):
        _comment(s, pid, did, f"замечание {i}", section=sid)

    got = _comments(s, pid)

    assert len(got) == lc.COMMENTS_MAX
    assert list(got.values())[-1].endswith("ещё 5 комментариев")


def test_open_comments_are_capped_by_tokens(doc: tuple[Session, ProjectId, int, int]) -> None:
    s, pid, did, sid = doc
    for _ in range(5):
        _comment(s, pid, did, "слово " * 600, section=sid)  # ~900 токенов каждый

    got = _comments(s, pid)

    assert sum(len(b) for b in got.values()) // 4 <= lc.COMMENTS_TOKENS + 10
    assert len(got) < 5
    assert "ещё" in list(got.values())[-1]
