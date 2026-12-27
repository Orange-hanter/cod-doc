"""ASI-078: детерминированные замечания линзы ``document`` — по тесту на правило."""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import DocumentStatus, DocumentType
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import comment_service, doc_service, finding_service, projection_service
from cod_doc.services.assist_service import TargetRef
from cod_doc.services.assist_service.checks import (
    CHECK_MAX_REMARKS,
    Remark,
    _figures,
    run_checks,
)
from cod_doc.services.assist_service.lenses import resolve_target
from cod_doc.services.doc_type_guides import section_outline
from cod_doc.services.finding_service import FindingSeed

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
CLEAN = "Текст без чисел и ссылок, достаточно длинный для живой секции."


@pytest.fixture
def s(engine_with_schema: Any, tmp_path: Any) -> Iterator[Session]:
    with transactional(make_session_factory(engine_with_schema)) as session:
        yield session


@pytest.fixture
def pid(s: Session, tmp_path: Any) -> int:
    p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
    s.add(p)
    s.flush()
    return p.row_id


def _doc(
    s: Session,
    pid: ProjectId,
    *bodies: str,
    status: DocumentStatus = DocumentStatus.ACTIVE,
    type: DocumentType = DocumentType.JOURNAL,
    key: str = "d",
) -> int:
    doc = doc_service.create(
        s, project_id=pid, doc_key=key, title="D", type=type, status=status, author=AUTHOR,
        owner=AUTHOR, path=f"docs/{key}.md", reindex=False,
    )  # fmt: skip
    assert doc.row_id is not None
    for pos, body in enumerate(bodies):
        doc_service.add_section(
            s, project_id=pid, document_id=doc.row_id, anchor=f"s{pos}", heading=f"S{pos}",
            level=2, position=pos, body=body, author=AUTHOR, reindex=False,
        )  # fmt: skip
    return doc.row_id


def _remarks(s: Session, pid: ProjectId, key: str = "d") -> list[Remark]:
    lens, info = resolve_target(s, pid, TargetRef("document", key))
    return list(run_checks(s, pid, lens, info))


def _rules(s: Session, pid: ProjectId, key: str = "d") -> list[str]:
    return [r.rule for r in _remarks(s, pid, key)]


def test_clean_document_has_no_remarks(s: Session, pid: ProjectId) -> None:
    _doc(s, pid, CLEAN)
    assert _remarks(s, pid) == []


def test_draft_not_ready(s: Session, pid: ProjectId) -> None:
    doc_id = _doc(s, pid, CLEAN, "", status=DocumentStatus.DRAFT)
    comment_service.create(s, project_id=pid, document_id=doc_id, body="Уточнить.", author=AUTHOR)
    (r,) = [r for r in _remarks(s, pid) if r.rule == "document.draft_not_ready"]
    assert (r.severity, r.ref) == ("warn", "document:d")
    assert "пустая секция s1" in r.text and "открытые комментарии: 1" in r.text
    assert "document.draft_not_ready" not in _rules(s, pid, key=_clean_active(s, pid))


def _clean_active(s: Session, pid: ProjectId) -> str:
    _doc(s, pid, CLEAN, "", key="active")  # пустая секция, но не черновик
    return "active"


def test_fewer_sections_than_type(s: Session, pid: ProjectId) -> None:
    _doc(s, pid, CLEAN, type=DocumentType.VISION)
    (r,) = [r for r in _remarks(s, pid) if r.rule == "document.fewer_sections_than_type"]
    assert r.severity == "info"
    assert str(len(section_outline("vision"))) in r.text
    assert len(section_outline("vision")) == 7  # перечень разобран из гайда


def test_number_without_link(s: Session, pid: ProjectId) -> None:
    _doc(
        s, pid,
        "Задержка выросла на 40%.\n\nРост 30% по [[doc:other]].\n\nРелиз v1.2.3 вышел 2026-01-02.",
        "```\nпорог 50%\n```\n\nОтвет за 200 мс.",
    )  # fmt: skip
    found = [r for r in _remarks(s, pid) if r.rule == "document.number_without_link"]
    assert [(r.ref, r.severity) for r in found] == [
        ("section:d#s0", "info"), ("section:d#s1", "info"),
    ]  # fmt: skip
    assert "40%" in found[0].text and "200 мс" in found[1].text


def test_number_without_link_capped(s: Session, pid: ProjectId) -> None:
    _doc(s, pid, "\n\n".join(f"Пункт {i}: 5%." for i in range(15)))
    found = [r for r in _remarks(s, pid) if r.rule == "document.number_without_link"]
    assert len(found) == 10


def test_broken_links(s: Session, pid: ProjectId) -> None:
    _doc(s, pid, "См. [[doc:nope]].")
    (r,) = [r for r in _remarks(s, pid) if r.rule == "document.broken_links"]
    assert r.ref == "section:d#s0" and "doc:nope" in r.text


def test_drift(s: Session, pid: ProjectId, monkeypatch: pytest.MonkeyPatch) -> None:
    _doc(s, pid, CLEAN)
    edited = SimpleNamespace(status=projection_service.DriftStatus.EDITED_IN_PLACE)
    monkeypatch.setattr(projection_service, "detect_drift", lambda *_a, **_k: edited)
    assert _rules(s, pid) == ["document.drift"]


def test_open_findings(s: Session, pid: ProjectId) -> None:
    _doc(s, pid, CLEAN)
    seed = FindingSeed(
        fingerprint="fp", source="ai_review", title="Устарело", severity="major", kind="stale",
        body="—", path="docs/d.md",
    )  # fmt: skip
    finding_service.ingest_findings(s, project_id=pid, source_run_id="r", seeds=[seed])
    assert _rules(s, pid) == ["document.open_findings"]


def test_run_checks_ceiling(s: Session, pid: ProjectId) -> None:
    _doc(s, pid, *(f"См. [[doc:nope{i}]]." for i in range(CHECK_MAX_REMARKS + 5)))
    found = _remarks(s, pid)
    assert len(found) == CHECK_MAX_REMARKS + 1
    assert "ещё 5" in found[-1].text


@pytest.mark.timeout(2)
def test_unclosed_fences_are_linear() -> None:
    """Тело из тысяч незакрытых ограждений: разбор линеен (регэксп с обратной ссылкой — нет)."""
    # длинная незакрытая черта: регэксп перебирал бы длину захвата × остаток тела
    body = "`" * 30_000 + "\n" + "\n".join("```x" for _ in range(5000)) + "\nРост на 40%."
    assert _figures("d", "s0", body) == []  # незакрытое ограждение тянется до конца тела
    closed = "```\nпорог 50%\n````\n\nОтвет за 200 мс.\n\n~~~\n10%\n"
    assert [r.text for r in _figures("d", "s0", closed)] == [
        "Число «200 мс» без ссылки на источник в том же абзаце."
    ]
