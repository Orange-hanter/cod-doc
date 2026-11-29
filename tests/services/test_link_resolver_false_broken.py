"""Ложно битые ссылки рутины ``link_integrity`` (2026-11-30, orakul и cod-doc).

Замер на сервере: из 2024 битых ссылок orakul ~1600 были исправны, но
резолвер их не понимал. Каждый тест — один такой класс:

- веб-роут ``/p/<slug>/docs/<key>``: ведущий ``/`` срезался, и искался
  документ ``p/<slug>/docs/<key>`` (933 ссылки);
- якорь подзаголовка или HTML-id внутри секции (``#t-r-product`` на
  ``<h4 id="t-r-product">``): резолвер знал только якоря секций H2 (578);
- каталог ``phase-0-unblock/``, у которого на узле нет файлов, но есть
  документы в БД (99);
- ссылка на код и картинку под корнем без рабочей копии исходников (340 в
  orakul, ~200 в cod-doc).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from cod_doc.domain.entities import DocumentStatus, DocumentType, LinkKind
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ADRModel, LinkModel, ProjectModel
from cod_doc.services import doc_service as docs
from cod_doc.services import link_service as links

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.orm import Session


def _project(session: Session, root: Path) -> int:
    now = datetime.now(UTC)
    proj = ProjectModel(slug="orakul", title="O", root_path=str(root), config_json={})
    proj.created = now
    proj.updated = now
    session.add(proj)
    session.flush()
    return proj.row_id


def _doc(session: Session, pid: int, key: str, *, body: str = "x", anchor: str = "intro") -> int:
    doc = docs.create(
        session,
        project_id=pid,
        doc_key=key,
        type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE,
        title=key,
        author="human:test",
        owner="human:test",
    )
    assert doc.row_id is not None
    sec = docs.add_section(
        session,
        project_id=pid,
        document_id=doc.row_id,
        anchor=anchor,
        heading=anchor,
        level=2,
        position=0,
        body=body,
        author="human:test",
    )
    assert sec.row_id is not None
    return sec.row_id


def _resolved(session: Session, section_id: int) -> dict[str, tuple[LinkKind, bool, str | None]]:
    return {
        link.raw: (link.kind, link.resolved, link.broken_reason)
        for link in links.resolve_section(session, section_id)
    }


@pytest.fixture
def factory(engine_with_schema):  # type: ignore[no-untyped-def]
    return make_session_factory(engine_with_schema)


def test_web_route_links_resolve_to_entities(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / ".git").mkdir()
    with transactional(factory) as session:
        pid = _project(session, tmp_path)
        _doc(session, pid, "architecture/flow-events", anchor="overview")
        session.add(
            ADRModel(project_id=pid, adr_id="ADR-019", title="t", status="accepted")
        )
        session.flush()
        sid = _doc(
            session,
            pid,
            "MASTER",
            body=(
                "[a](/p/orakul/docs/architecture/flow-events) "
                "[b](/p/orakul/docs/architecture/flow-events#overview) "
                "[c](/p/orakul/adr/ADR-019) "
                "[d](/p/orakul/roadmap) "
                "[e](/p/orakul/docs/nope)"
            ),
        )
        got = _resolved(session, sid)
    assert got["[a](/p/orakul/docs/architecture/flow-events)"][:2] == (LinkKind.MARKDOWN, True)
    assert got["[b](/p/orakul/docs/architecture/flow-events#overview)"][:2] == (
        LinkKind.SECTION,
        True,
    )
    assert got["[c](/p/orakul/adr/ADR-019)"][:2] == (LinkKind.ADR, True)
    assert got["[d](/p/orakul/roadmap)"][:2] == (LinkKind.URL, True)
    # Настоящая битая ссылка остаётся битой — с ключом без веб-префикса.
    assert got["[e](/p/orakul/docs/nope)"] == (
        LinkKind.MARKDOWN,
        False,
        "document not found: nope",
    )


def test_stored_web_route_row_is_reclassified_on_verify(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """Строки, записанные старым парсером как markdown, чинит обычный verify."""
    (tmp_path / ".git").mkdir()
    with transactional(factory) as session:
        pid = _project(session, tmp_path)
        session.add(
            ADRModel(project_id=pid, adr_id="ADR-019", title="t", status="accepted")
        )
        session.flush()
        sid = _doc(session, pid, "MASTER", body="[c](/p/orakul/adr/ADR-019)")
        links.sync_section(session, sid)
        row = session.query(LinkModel).filter_by(from_section_id=sid).one()
        row.kind = LinkKind.MARKDOWN.value
        row.resolved = False
        session.flush()

        report = links.verify_section(session, sid)
        assert report.broken == 0
        assert (row.kind, row.resolved, row.to_adr_id) == ("adr", True, "ADR-019")


def test_anchor_on_subheading_or_html_id(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / ".git").mkdir()
    body = (
        "### 3.6 Ступени ARAR и измеримость (2026-10-04)\n\n"
        '<h4 id="t-r-product"><code>product</code></h4>\n\n'
        "#### 1. After the commit\n"
    )
    with transactional(factory) as session:
        pid = _project(session, tmp_path)
        _doc(session, pid, "kpi", body=body, anchor="3-каталог")
        sid = _doc(
            session,
            pid,
            "vision",
            body=(
                "[a](kpi.md#36-ступени-arar-и-измеримость-2026-10-04) "
                "[b](kpi.md#t-r-product) "
                "[c](kpi.md#1-after-the-commit) "
                "[d](kpi.md#нет-такого)"
            ),
        )
        got = _resolved(session, sid)
    assert got["[a](kpi.md#36-ступени-arar-и-измеримость-2026-10-04)"][1] is True
    assert got["[b](kpi.md#t-r-product)"][1] is True
    assert got["[c](kpi.md#1-after-the-commit)"][1] is True
    assert got["[d](kpi.md#нет-такого)"][1:] == (False, "anchor not found: нет-такого")


def test_intra_doc_anchor_on_html_id(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / ".git").mkdir()
    with transactional(factory) as session:
        pid = _project(session, tmp_path)
        sid = _doc(
            session,
            pid,
            "db-schema",
            body='<h4 id="t-r-dish">dish</h4>\n\n[x](#t-r-dish)',
        )
        got = _resolved(session, sid)
    assert got["[x](#t-r-dish)"][1] is True


def test_directory_link_resolves_by_docs_in_db(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / ".git").mkdir()
    with transactional(factory) as session:
        pid = _project(session, tmp_path)
        _doc(session, pid, "roadmap/phase-0-unblock/plan")
        sid = _doc(
            session,
            pid,
            "roadmap/README",
            body="[a](phase-0-unblock/) [b](phase-9-nope/) [c](../docs/)",
        )
        got = _resolved(session, sid)
    assert got["[a](phase-0-unblock/)"][1] is True
    assert got["[b](phase-9-nope/)"][1] is False
    assert got["[c](../docs/)"][1] is True


def test_file_refs_unverifiable_without_source_checkout(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """Снапшот документации без ``.git``: код и картинки не проверить — не битые."""
    with transactional(factory) as session:
        pid = _project(session, tmp_path)
        sid = _doc(
            session,
            pid,
            "guide",
            body=(
                "[a](../client/src/api.ts) [b](assets/02-overview.png) "
                "[c](cod_doc/infra/models/) [d](missing-doc.md)"
            ),
        )
        got = _resolved(session, sid)
    assert got["[a](../client/src/api.ts)"][:2] == (LinkKind.CODE, True)
    assert got["[b](assets/02-overview.png)"][1] is True
    assert got["[c](cod_doc/infra/models/)"][1] is True
    # Документ проверяется по БД, а не по диску: отсутствие исходников не прощает его.
    assert got["[d](missing-doc.md)"][1] is False


def test_file_refs_still_broken_in_a_checkout(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    (tmp_path / ".git").mkdir()
    with transactional(factory) as session:
        pid = _project(session, tmp_path)
        sid = _doc(session, pid, "guide", body="[a](src/api.ts) [b](assets/x.png)")
        got = _resolved(session, sid)
    assert got["[a](src/api.ts)"][1] is False
    assert got["[b](assets/x.png)"][1] is False
