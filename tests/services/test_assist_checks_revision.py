"""ASI-079: замечание линзы ``revision`` — изменён якорь, на который ссылаются извне."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import DocumentStatus, DocumentType, EntityKind
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel, SectionModel
from cod_doc.services import doc_service, revision_service
from cod_doc.services.assist_service import TargetRef
from cod_doc.services.assist_service.checks import REVISION_LINKS_HEAD, Remark, run_checks
from cod_doc.services.assist_service.lenses import resolve_target

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"


@pytest.fixture
def s(engine_with_schema: Any) -> Iterator[Session]:
    with transactional(make_session_factory(engine_with_schema)) as session:
        yield session


@pytest.fixture
def pid(s: Session, tmp_path: Any) -> int:
    p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
    s.add(p)
    s.flush()
    return p.row_id


def _doc(s: Session, pid: ProjectId, key: str, sections: dict[str, str]) -> int:
    doc = doc_service.create(
        s, project_id=pid, doc_key=key, title=f"Doc {key}", type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE, author=AUTHOR, path=f"docs/{key}.md", owner=AUTHOR,
        reindex=False,
    )  # fmt: skip
    assert doc.row_id is not None
    for pos, (anchor, body) in enumerate(sections.items()):
        doc_service.add_section(
            s, project_id=pid, document_id=doc.row_id, anchor=anchor, heading=anchor.title(),
            level=2, position=pos, body=body, author=AUTHOR, reindex=False,
        )  # fmt: skip
    return doc.row_id


def _last(s: Session, pid: ProjectId, kind: EntityKind, row_id: int) -> str:
    return revision_service.list_for_entity(s, kind, row_id, limit=1, project_id=pid)[
        -1
    ].revision_id


def _remarks(s: Session, pid: ProjectId, revision_id: str) -> list[Remark]:
    lens, info = resolve_target(s, pid, TargetRef("revision", revision_id))
    return list(run_checks(s, pid, lens, info))


def _patch(s: Session, pid: ProjectId, doc_id: int, anchor: str) -> str:
    doc_service.patch_section(
        s, project_id=pid, document_id=doc_id, anchor=anchor, new_body="Новое тело.",
        author=AUTHOR, reindex=False,
    )  # fmt: skip
    sec = s.query(SectionModel).filter_by(document_id=doc_id, anchor=anchor).one()
    return _last(s, pid, EntityKind.SECTION, sec.row_id)


def test_changed_anchor_with_incoming_links(s: Session, pid: ProjectId) -> None:
    guide = _doc(s, pid, "guide", {"intro": "Вступление.", "setup": "Установка."})
    sources = {f"r{n}": "См. [[doc:guide#intro]] и [[doc:guide]]." for n in range(6)}
    _doc(s, pid, "other", sources)
    _doc(s, pid, "whole", {"w": "Весь документ: [[doc:guide]]."})  # без якоря — не считается

    got = _remarks(s, pid, _patch(s, pid, guide, "intro"))
    assert [(r.rule, r.severity, r.ref) for r in got] == [
        ("revision.referenced_anchor_changed", "warn", "section:guide#intro")
    ]
    text = got[0].text
    assert "guide#intro" in text
    shown = [f"other#r{n}" for n in range(REVISION_LINKS_HEAD)]
    assert all(ref in text for ref in shown), text
    assert "other#r5" not in text and "ещё 1" in text
    assert "whole#w" not in text
    assert set(got[0].sources) == {f"section:other#r{n}" for n in range(6)}

    # секция без входящих ссылок на якорь
    assert _remarks(s, pid, _patch(s, pid, guide, "setup")) == []

    # удаление секции, на которую ссылаются, — ошибка
    doc_service.delete_section(
        s, project_id=pid, document_id=guide, anchor="intro", author=AUTHOR, reindex=False
    )
    deleted = _remarks(s, pid, _last(s, pid, EntityKind.DOCUMENT, guide))
    assert [(r.rule, r.severity) for r in deleted] == [
        ("revision.referenced_anchor_changed", "error")
    ]
    assert "other#r0" in deleted[0].text
