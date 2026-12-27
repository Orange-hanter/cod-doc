"""ASI-079: замечание линзы ``section`` — тело сократилось относительно предыдущей ревизии."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.domain.entities import DocumentStatus, DocumentType
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import doc_service
from cod_doc.services.assist_service import TargetRef
from cod_doc.services.assist_service.checks import SECTION_SHRINK_RATIO, Remark, run_checks
from cod_doc.services.assist_service.lenses import resolve_target

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
LINES = 10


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


@pytest.fixture
def doc_id(s: Session, pid: ProjectId) -> int:
    doc = doc_service.create(
        s, project_id=pid, doc_key="d", title="D", type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE, author=AUTHOR, owner=AUTHOR, reindex=False,
    )  # fmt: skip
    assert doc.row_id is not None
    doc_service.add_section(
        s, project_id=pid, document_id=doc.row_id, anchor="a", heading="A", level=2,
        position=0, body=_body(LINES), author=AUTHOR, reindex=False,
    )  # fmt: skip
    return doc.row_id


def _body(n: int) -> str:
    # строки списка «-- …» в диффе выглядят как заголовок «--- …»: счёт их не теряет
    return "\n".join(f"-- пункт {i}" for i in range(n))


def _patch(s: Session, pid: ProjectId, doc_id: int, body: str) -> None:
    doc_service.patch_section(
        s, project_id=pid, document_id=doc_id, anchor="a", new_body=body, author=AUTHOR,
        reindex=False,
    )  # fmt: skip


def _remarks(s: Session, pid: ProjectId) -> list[Remark]:
    lens, info = resolve_target(s, pid, TargetRef("section", "d#a"))
    return list(run_checks(s, pid, lens, info))


def test_shrunk_since_previous_revision(s: Session, pid: ProjectId, doc_id: int) -> None:
    assert _remarks(s, pid) == []  # первая ревизия: сравнивать не с чем

    keep = int(LINES * (1 - SECTION_SHRINK_RATIO))  # ровно на порог — не замечание
    _patch(s, pid, doc_id, _body(keep))
    assert _remarks(s, pid) == []

    _patch(s, pid, doc_id, _body(LINES))
    _patch(s, pid, doc_id, _body(keep - 1))  # сокращение больше порога
    got = _remarks(s, pid)
    assert [(r.rule, r.severity, r.ref) for r in got] == [("section.shrunk", "info", "section:d#a")]
    assert "60%" in got[0].text

    _patch(s, pid, doc_id, _body(LINES))  # выросла — пусто
    assert _remarks(s, pid) == []
