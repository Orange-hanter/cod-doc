"""DocService — write-path for documents and their sections.

Public API:
- `create` — persist a new document (with empty section list); writes initial
  `entity_kind=DOCUMENT` revision.
- `get` / `get_sections` / `render_body` — read-paths. `render_body` reads from
  the `document_body` view (DATA_MODEL §4.3a).
- `add_section` / `patch_section` / `delete_section` — section-level
  write-paths; each writes an `entity_kind=SECTION` revision with a unified
  diff. `patch_section` raises if the anchor is unknown — use `add_section` to
  create. `delete_section` removes one section and renumbers the rest.
- `rename` — change `doc_key` / `path`; writes `entity_kind=DOCUMENT` revision.
  Cascade-update of incoming links is a stub here (real implementation:
  COD-013, LinkService.rename_cascade).

Conventions:
- All mutating ops require an `author` (per DATA_MODEL §3.5: 'agent:…',
  'human:…', 'mcp:…').
- `create` gates frontmatter through `validation.audit_frontmatter` and
  escalates `severity=error` issues (FM-002, FM-003) to `ValidationError`.
  FM-004/FM-005 freshness rules stay advisory.
- Caller owns the transaction (`transactional()` from `cod_doc.infra.db`).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import PurePath
from typing import TYPE_CHECKING, NamedTuple, TypedDict, final

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from cod_doc.domain.entities import (
    Document,
    DocumentStatus,
    DocumentType,
    EntityKind,
    Section,
    Sensitivity,
)
from cod_doc.domain.relations import RefKind
from cod_doc.infra import ordering, sync_capture, sync_registry, sync_withdraw
from cod_doc.infra.models import DocumentModel, SectionModel
from cod_doc.infra.repositories import DocumentRepository, SectionRepository
from cod_doc.services import activity_service, doc_events, entity_events, search_service, validation
from cod_doc.services import revision_service as rev

# SVC-004: классы живут в листовом `doc_errors`; здесь реэкспорт под прежними именами.
from cod_doc.services.doc_errors import DocumentNotFoundError as DocumentNotFoundError
from cod_doc.services.doc_errors import SectionAlreadyExistsError as SectionAlreadyExistsError
from cod_doc.services.doc_errors import SectionNotFoundError as SectionNotFoundError
from cod_doc.services.markdown_parse import slugify

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import YamlValue


class DeleteResult(NamedTuple):
    """Metadata returned by ``delete`` / ``list_delete_candidates``."""

    doc_key: str
    title: str
    section_count: int


def _content_hash(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _unified_diff(old: str, new: str, *, label: str) -> str:
    return "".join(
        difflib.unified_diff(
            old.splitlines(keepends=True),
            new.splitlines(keepends=True),
            fromfile=label,
            tofile=label,
            lineterm="",
        )
    )


def _create_diff(body: str, *, label: str) -> str:
    return "".join(
        difflib.unified_diff(
            [],
            body.splitlines(keepends=True),
            fromfile="/dev/null",
            tofile=label,
            lineterm="",
        )
    )


def _delete_diff(body: str, *, label: str) -> str:
    return "".join(
        difflib.unified_diff(
            body.splitlines(keepends=True),
            [],
            fromfile=label,
            tofile="/dev/null",
            lineterm="",
        )
    )


def content_hash(body: str) -> str:
    """Hash a section body the way the stored `content_hash` column is built."""
    return _content_hash(body)


def section_label(doc_key: str, anchor: str) -> str:
    """Label the SECTION revisions of this document carry in their diffs."""
    return f"section:{doc_key}#{anchor}"


def section_diff(old_body: str, new_body: str, *, doc_key: str, anchor: str) -> str:
    """Unified diff of a section-body change — byte-identical to what
    `patch_section` stores in the revision.

    Public so that the `--dry-run` previews of the MCP and CLI surfaces show
    exactly the text the revision would record, instead of each surface
    re-deriving the format and drifting from it (STO-010 / STO-011).
    """
    return _unified_diff(old_body, new_body, label=section_label(doc_key, anchor))


def section_create_diff(body: str, *, doc_key: str, anchor: str) -> str:
    """Unified diff `add_section` stores for a brand-new section."""
    return _create_diff(body, label=section_label(doc_key, anchor))


def section_delete_diff(body: str, *, doc_key: str, anchor: str) -> str:
    """Unified diff `delete_section` stores when a section is removed.

    The mirror image of `section_create_diff`: the whole body leaves as `-`
    lines, so the revision carries the text that was dropped and a human can
    read it back out of history.
    """
    return _delete_diff(body, label=section_label(doc_key, anchor))


def _require_doc(session: Session, document_id: int, project_id: ProjectId) -> DocumentModel:
    """Документ по row_id — только документ проекта ``project_id`` (AFT-024).

    ``document_id`` — row_id на всю hub-БД: без сверки проекта мутация по
    перебранному id правила бы документ соседа. Документ чужого проекта — тот
    же `DocumentNotFoundError`, его существование не раскрывается.
    """
    model = session.get(DocumentModel, document_id)
    if model is None or model.project_id != project_id:
        raise DocumentNotFoundError(f"document #{document_id}")
    return model


def _gate_frontmatter(
    *,
    type: DocumentType,
    status: DocumentStatus,
    owner: str | None,
    frontmatter: Mapping[str, YamlValue] | None,
) -> None:
    """Escalate `severity=error` advisory frontmatter issues to ValidationError.

    Write-path gate (COD-020): the caller must satisfy FM-002 (active⇒owner)
    and FM-003 (source_of_truth=false⇒canonical_source). FM-004/FM-005 are
    advisory and stay non-fatal — they're surfaced by `cod-doc audit`.
    """
    fm = frontmatter or {}
    sot = bool(fm.get("source_of_truth", True))
    issues = validation.audit_frontmatter(
        type=type,
        status=status,
        owner=owner,
        source_of_truth=sot,
        frontmatter=fm,
    )
    for issue in issues:
        if issue.severity == "error":
            raise validation.ValidationError(issue.code, issue.message, **issue.details)


def create(
    session: Session,
    *,
    project_id: ProjectId,
    doc_key: str,
    type: DocumentType,
    status: DocumentStatus,
    title: str,
    author: str,
    path: str | None = None,
    sensitivity: Sensitivity = Sensitivity.INTERNAL,
    owner: str | None = None,
    source_of_truth: bool | None = None,
    preamble: str = "",
    frontmatter: Mapping[str, YamlValue] | None = None,
    reason: str | None = None,
    reindex: bool = True,
) -> Document:
    """Persist a new document and write its initial revision.

    ``reindex=False`` — see :func:`add_section`.
    """
    _gate_frontmatter(
        type=type,
        status=status,
        owner=owner,
        frontmatter=frontmatter,
    )
    effective_path = path or f"{doc_key}.md"
    validation.validate_doc_path(effective_path)
    now = datetime.now(UTC)
    fm_source = (frontmatter or {}).get("source_of_truth")
    effective_source_of_truth = (
        fm_source
        if source_of_truth is None and isinstance(fm_source, bool)
        else (True if source_of_truth is None else source_of_truth)
    )
    doc = DocumentRepository(session).add(
        Document(
            project_id=project_id,
            doc_key=doc_key,
            path=effective_path,
            type=type,
            status=status,
            title=title,
            source_of_truth=effective_source_of_truth,
            sensitivity=sensitivity,
            owner=owner,
            preamble=preamble,
            frontmatter=dict(frontmatter or {}),
            created=now,
            last_updated=now,
        )
    )
    assert doc.row_id is not None
    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.DOCUMENT,
        entity_id=doc.row_id,
        author=author,
        diff=_create_diff(preamble, label=f"document:{doc_key}"),
        reason=reason or "create",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "doc.created",
        author,
        scope_kind="doc",
        scope_id=doc_key,
        payload={"type": type.value, "status": status.value, "path": effective_path},
        summary=f"Document {doc_key} created",
    )
    # ADO-211: без этого документ из doc_create не находился поиском.
    if reindex:
        search_service.index_doc(session, project_id=project_id, doc_key=doc_key)
    return doc


def get(session: Session, project_id: ProjectId, doc_key: str) -> Document | None:
    return DocumentRepository(session).get_by_key(project_id, doc_key)


def get_by_path(session: Session, project_id: ProjectId, path: str) -> Document | None:
    """Документ по пути его markdown-проекции. См. ADO-109."""
    return DocumentRepository(session).get_by_path(project_id, path)


def list_for_project(session: Session, project_id: ProjectId) -> list[Document]:
    return DocumentRepository(session).list_for_project(project_id)


def _owned_doc(session: Session, document_id: int, project_id: ProjectId) -> DocumentModel | None:
    """Документ ``document_id``, если он принадлежит проекту; иначе None (AFT-024)."""
    doc = session.get(DocumentModel, document_id)
    return doc if doc is not None and doc.project_id == project_id else None


def get_section_by_id(
    session: Session, section_id: int, *, project_id: ProjectId
) -> Section | None:
    """Return one Section domain object by its row_id, or None.

    ``project_id`` обязателен (AFT-024): ``section_id`` — row_id на всю hub-БД;
    секция документа чужого проекта — None, как несуществующая.
    """
    sec_model = session.get(SectionModel, section_id)
    if sec_model is None or _owned_doc(session, sec_model.document_id, project_id) is None:
        return None
    return SectionRepository(session).get(sec_model.row_id)


def get_doc_by_id(session: Session, document_id: int, *, project_id: ProjectId) -> Document | None:
    """Return one Document domain object by its row_id, or None.

    Документ чужого проекта — None (AFT-024), как и несуществующий.
    """
    if _owned_doc(session, document_id, project_id) is None:
        return None
    return DocumentRepository(session).get(document_id)


def get_sections(session: Session, document_id: int, *, project_id: ProjectId) -> list[Section]:
    """Секции документа по порядку; у документа чужого проекта — пусто (AFT-024)."""
    if _owned_doc(session, document_id, project_id) is None:
        return []
    return SectionRepository(session).list_for_document(document_id)


def read_sections(
    session: Session, document_id: int, anchors: Sequence[str], *, project_id: ProjectId
) -> list[SectionRead | SectionMiss]:
    """Тела секций документа по якорям — AFT-009 (RFC 27 F10).

    Контракт: результат в порядке запроса, повторы якорей схлопнуты (первое
    вхождение держит позицию). Найденная секция — ровно
    ``{anchor, heading, level, body, content_hash, head_revision_id}``;
    ненайденная — структурный miss по конвенции PCA-938 (как у ``task_get``):
    ``{anchor, found: False, hint, available_anchors, related_tools}``, где
    ``available_anchors`` — якоря документа в порядке ``position``.

    Фильтр по якорю стоит в SQL, а не поверх ``get_sections`` или view
    ``document_body``: чтение одной секции не должно тянуть тела остальных.
    Якоря для miss читаются отдельным SELECT одной колонки и только когда miss
    есть. Head всех найденных секций — одним запросом
    (``revision_service.heads_for_entities``); ``head_revision_id`` годится
    как ``expected_parent_revision_id`` для :func:`patch_section`.

    Только чтение: ни ревизий, ни activity-событий.

    Raises ValueError: пустой ``anchors`` или документа нет.
    """
    requested = list(dict.fromkeys(anchors))
    if not requested:
        raise ValueError("anchors must not be empty")
    # AFT-023: document_id — row_id на всю hub-БД; документ чужого проекта —
    # тот же «not found», его существование не раскрывается.
    doc = _owned_doc(session, document_id, project_id)
    if doc is None:
        raise ValueError(f"document #{document_id} not found")

    rows = session.execute(
        select(SectionModel).where(
            SectionModel.document_id == document_id, SectionModel.anchor.in_(requested)
        )
    ).scalars()
    by_anchor = {row.anchor: row for row in rows}
    heads = rev.heads_for_entities(
        session,
        EntityKind.SECTION,
        [row.row_id for row in by_anchor.values()],
        project_id=doc.project_id,
    )

    available: list[str] | None = None
    result: list[SectionRead | SectionMiss] = []
    for anchor in requested:
        row = by_anchor.get(anchor)
        if row is not None:
            result.append(
                {
                    "anchor": row.anchor,
                    "heading": row.heading,
                    "level": row.level,
                    "body": row.body,
                    "content_hash": row.content_hash,
                    "head_revision_id": heads[row.row_id],
                }
            )
            continue
        if available is None:
            available = list(
                session.execute(
                    select(SectionModel.anchor)
                    .where(SectionModel.document_id == document_id)
                    .order_by(*ordering.order_by(SectionModel))
                ).scalars()
            )
        result.append(
            {
                "anchor": anchor,
                "found": False,
                "hint": (
                    f"anchor '{anchor}' not found in document '{doc.doc_key}'; "
                    "pick one of available_anchors"
                ),
                "available_anchors": available,
                "related_tools": ["doc_get"],
            }
        )
    return result


def render_body(session: Session, document_id: int, *, project_id: ProjectId) -> str | None:
    """Full body via the `document_body` view; None if document is absent.

    Returns preamble + concatenated section bodies (with markdown headings),
    in `section.position` order — see DATA_MODEL §4.3a. Документ чужого
    проекта — None, как отсутствующий (AFT-024).
    """
    if _owned_doc(session, document_id, project_id) is None:
        return None
    return session.execute(
        text("SELECT body FROM document_body WHERE document_id = :d"),
        {"d": document_id},
    ).scalar_one_or_none()


def add_section(
    session: Session,
    *,
    project_id: ProjectId,
    document_id: int,
    anchor: str,
    heading: str,
    level: int,
    position: int,
    body: str,
    author: str,
    reason: str | None = None,
    reindex: bool = True,
) -> Section:
    """Add a new section to a document; writes a SECTION revision.

    ``reindex=False`` — for callers that add many sections and index the
    document once at the end (``import_service``): the FTS row is built from
    every section, so per-call reindexing is quadratic in section count.

    Raises `SectionAlreadyExistsError` if a section with the same anchor
    already exists in this document.
    """
    doc = _require_doc(session, document_id, project_id)

    try:
        # Use a savepoint so that an IntegrityError on duplicate anchor rolls
        # back only the nested transaction, leaving the outer session usable.
        with session.begin_nested():
            section = SectionRepository(session).add(
                Section(
                    document_id=document_id,
                    anchor=anchor,
                    heading=heading,
                    level=level,
                    position=position,
                    body=body,
                    content_hash=_content_hash(body),
                    # CLO-004: один ранг между соседями; их ранги и позиции не
                    # трогаются — существующие секции не перенумеровываются.
                    rank=ordering.insert_rank(
                        session, SectionModel, position=position, document_id=document_id
                    ),
                )
            )
    except IntegrityError as exc:
        raise SectionAlreadyExistsError(
            f"section {anchor!r} already exists in document #{document_id}"
        ) from exc
    assert section.row_id is not None

    doc.last_updated = datetime.now(UTC)
    rev.write(
        session,
        project_id=doc.project_id,
        entity_kind=EntityKind.SECTION,
        entity_id=section.row_id,
        author=author,
        diff=section_create_diff(body, doc_key=doc.doc_key, anchor=anchor),
        reason=reason or "add_section",
    )
    activity_service.emit_for_write(
        session,
        doc.project_id,
        "doc.section_added",
        author,
        scope_kind="doc",
        scope_id=doc.doc_key,
        payload={"anchor": anchor, "heading": heading, "position": position},
        summary=f"Document {doc.doc_key}: section {anchor} added",
    )
    _sync_section_links_safe(session, section.row_id)
    if reindex:
        search_service.index_doc(session, project_id=doc.project_id, doc_key=doc.doc_key)
    return section


SKIP_AUTO_LINK_SYNC = "_cod_doc_skip_auto_link_sync"


def _sync_section_links_safe(session: Session, section_id: int) -> None:
    """COD-079: refresh the parsed-link rows for a section after a write.

    Best-effort: any error is logged but never bubbles up — the document
    write is the primary operation, links are derived data we can rebuild
    later via `cod-doc link backfill`.

    Callers that manage link rows themselves (e.g. ``rename_cascade``,
    which pre-updates link.raw + to_doc_key in place before patching the
    body) can opt out by setting ``session.info[SKIP_AUTO_LINK_SYNC] = True``
    for the duration of their work; the cascade re-asserts the resolved
    state on its own and a redundant auto-sync would wipe it.
    """
    if session.info.get(SKIP_AUTO_LINK_SYNC):
        return
    try:
        # SVC-007: ссылки ведёт подписчик (`link_service.doc_event_handlers`).
        doc_events.publish(doc_events.SectionWritten(session, section_id))
    except doc_events.MissingSubscriberError:
        # Не сбой подписчика, а пропущенная точка входа — её не глотаем.
        raise
    except Exception:
        import logging

        logging.getLogger("cod_doc.services.doc_service").warning(
            "sync_section failed for section_id=%s — links will be out of date "
            "until next manual sync",
            section_id,
            exc_info=True,
        )


def patch_section(
    session: Session,
    *,
    project_id: ProjectId,
    document_id: int,
    anchor: str,
    new_body: str,
    author: str,
    reason: str | None = None,
    expected_parent_revision_id: str | object | None = rev.NO_PARENT_CHECK,
    reindex: bool = True,
) -> Section:
    """Replace a section's body; writes a SECTION revision with unified diff.

    ``reindex=False`` — see :func:`add_section`.

    No-op if `new_body` equals the current body (no row update, no revision).
    """
    doc = _require_doc(session, document_id, project_id)

    stmt = select(SectionModel).where(
        SectionModel.document_id == document_id, SectionModel.anchor == anchor
    )
    sec_model = session.execute(stmt).scalar_one_or_none()
    if sec_model is None:
        raise SectionNotFoundError(f"section {doc.doc_key}#{anchor}")

    if sec_model.body == new_body:
        no_change = SectionRepository(session).get(sec_model.row_id)
        assert no_change is not None
        return no_change

    diff = section_diff(sec_model.body, new_body, doc_key=doc.doc_key, anchor=anchor)
    sec_model.body = new_body
    sec_model.content_hash = _content_hash(new_body)
    doc.last_updated = datetime.now(UTC)
    session.flush()

    rev.write(
        session,
        project_id=doc.project_id,
        entity_kind=EntityKind.SECTION,
        entity_id=sec_model.row_id,
        author=author,
        diff=diff,
        reason=reason,
        expected_parent_revision_id=expected_parent_revision_id,
    )
    activity_service.emit_for_write(
        session,
        doc.project_id,
        "doc.section_updated",
        author,
        scope_kind="section",
        scope_id=f"{doc.doc_key}#{anchor}",
        payload={"anchor": anchor},
        summary=f"Document {doc.doc_key}: section {anchor} updated",
    )
    _sync_section_links_safe(session, sec_model.row_id)
    if reindex:
        search_service.index_doc(session, project_id=doc.project_id, doc_key=doc.doc_key)
    refreshed = SectionRepository(session).get(sec_model.row_id)
    assert refreshed is not None
    return refreshed


def _renumber_positions(session: Session, document_id: int) -> None:
    """Make `section.position` dense again — 0…n-1 in current display order.

    `position` is an index in the document, not an opaque sort key:
    `add_section` appends at `max(position) + 1` and the import path assigns
    positions straight from the file's heading order. A hole left by a
    deletion would keep rendering correctly (the `document_body` view only
    sorts) while making every position number off by one against the file.

    Ties on `position` are broken by `row_id` — insertion order — so an
    existing document that already had duplicate positions comes out stable
    instead of shuffling on each call.
    """
    rows = (
        session.execute(
            select(SectionModel)
            .where(SectionModel.document_id == document_id)
            .order_by(*ordering.order_by(SectionModel))
        )
        .scalars()
        .all()
    )
    changed = False
    for index, row in enumerate(rows):
        if row.position != index:
            row.position = index
            changed = True
    if changed:
        session.flush()


def delete_section(
    session: Session,
    *,
    project_id: ProjectId,
    document_id: int,
    anchor: str,
    author: str,
    reason: str | None = None,
    reindex: bool = True,
) -> Section:
    """Remove one section from a document; writes a DOCUMENT revision + event.

    The missing counterpart of `add_section`. Until ADO-213 there was no
    delete path at all — not in this service, not on the CLI, not on MCP —
    and that is the whole mechanism behind the orphaned sections: a heading
    dropped from a markdown file stayed in the DB forever, because
    `import_or_update_markdown` could only patch or append. `doc accept` then
    pinned the file hash into `content_sha256_head` and `detect_drift`
    reported `in_sync` over the divergence.

    Remaining sections are renumbered (`_renumber_positions`) so the index
    stays dense.

    Raises `SectionNotFoundError` when the anchor is unknown.

    Returns the `Section` as it was immediately before deletion — by the time
    the caller holds it the row is gone.

    The revision hangs on the **document**, not on the deleted section, by the
    precedent of `task_service.remove_dependency` (history on the living
    owner). A SECTION revision would point at a row id that no longer exists,
    and `SectionModel.row_id` has no AUTOINCREMENT: SQLite may hand the same id
    to the next section, gluing two sections' histories together — and a
    revert of this revision would then write the old body into someone else's
    section. The diff is JSON with ``op="delete_section"`` and carries the
    removed body (the unified ``section_delete_diff`` text, byte-identical to
    the `--dry-run` preview), so the content stays recoverable by hand.
    `revert_service._revert_document` reverts only ``op="rename"`` and
    answers this one with `RevertNotSupportedError` — an explicit refusal.

    ``reindex=False`` — see :func:`add_section`.
    """
    doc = _require_doc(session, document_id, project_id)

    stmt = select(SectionModel).where(
        SectionModel.document_id == document_id, SectionModel.anchor == anchor
    )
    sec_model = session.execute(stmt).scalar_one_or_none()
    if sec_model is None:
        raise SectionNotFoundError(f"section {doc.doc_key}#{anchor}")

    removed = SectionRepository(session).get(sec_model.row_id)
    assert removed is not None
    diff = json.dumps(
        {
            "op": "delete_section",
            "anchor": anchor,
            "heading": removed.heading,
            "position": removed.position,
            "diff": section_delete_diff(sec_model.body, doc_key=doc.doc_key, anchor=anchor),
        },
        ensure_ascii=False,
    )

    # link rows cascade with the section (ORM `delete-orphan` on
    # `outgoing_links`), doc_comment rows via the DB-level FK CASCADE.
    entity_events.publish_deleted(
        session,
        project_id,
        RefKind.SECTION,
        sec_model.uid,
        key=f"{doc.doc_key}#{anchor}",
        author=author,
    )
    session.delete(sec_model)
    session.flush()
    _renumber_positions(session, document_id)

    doc.last_updated = datetime.now(UTC)
    activity_service.write_revision_and_emit_event(
        session,
        project_id=doc.project_id,
        entity_kind=EntityKind.DOCUMENT,
        entity_id=document_id,
        author=author,
        diff=diff,
        reason=reason or "delete_section",
        activity_kind="doc.section_deleted",
        activity_scope_kind="section",
        activity_scope_id=f"{doc.doc_key}#{anchor}",
        activity_payload={
            "anchor": anchor,
            "heading": removed.heading,
            "position": removed.position,
        },
        activity_summary=f"Document {doc.doc_key}: section {anchor} deleted",
    )
    session.flush()
    if reindex:
        search_service.index_doc(session, project_id=doc.project_id, doc_key=doc.doc_key)
    return removed


class SectionMove(NamedTuple):
    """Result of :func:`move_section`.

    ``order`` — anchors of the whole document after the move, in display order;
    ``from_position == to_position`` means no-op (nothing written).
    """

    section: Section
    from_position: int
    to_position: int
    order: list[str]


def move_section(
    session: Session,
    *,
    project_id: ProjectId,
    document_id: int,
    anchor: str,
    position: int,
    author: str,
    reason: str | None = None,
) -> SectionMove:
    """Move one section to index ``position`` inside its document (DEBT-007).

    The section row stays — ``row_id``, body and SECTION revision history are
    untouched; only ``position`` of the sections between the old and the new
    index shifts. Before this, reordering meant delete + add (new row, history
    cut off — ADO-215) or reordering headings in the file and ``doc import
    --replace``.

    Positions are made dense first (:func:`_renumber_positions`), so
    ``position`` is a plain index: ``0 … n-1``; anything else raises
    ``ValidationError("DM-002")``. Unknown anchor → `SectionNotFoundError`.

    The revision hangs on the document (``op="move_section"``), by the
    precedent of :func:`delete_section`: order is a property of the document,
    not of one section. Moving to the current index is a no-op.
    """
    doc = _require_doc(session, document_id, project_id)
    _renumber_positions(session, document_id)
    rows = list(
        session.execute(
            select(SectionModel)
            .where(SectionModel.document_id == document_id)
            .order_by(*ordering.order_by(SectionModel))
        )
        .scalars()
        .all()
    )
    moving = next((r for r in rows if r.anchor == anchor), None)
    if moving is None:
        raise SectionNotFoundError(f"section {doc.doc_key}#{anchor}")
    if not 0 <= position < len(rows):
        raise validation.ValidationError(
            "DM-002",
            f"position {position} is out of range 0…{len(rows) - 1} for {doc.doc_key}",
            position=position,
        )

    from_position = moving.position
    if from_position != position:
        # CLO-004: новый ранг только у перемещаемой секции; position — индекс,
        # пересчитанный из ранга.
        rows = ordering.place(rows, moving, position)
        ordering.renumber(rows)
        doc.last_updated = datetime.now(UTC)
        session.flush()
        activity_service.write_revision_and_emit_event(
            session,
            project_id=doc.project_id,
            entity_kind=EntityKind.DOCUMENT,
            entity_id=document_id,
            author=author,
            diff=json.dumps(
                {"op": "move_section", "anchor": anchor, "from": from_position, "to": position},
                ensure_ascii=False,
            ),
            reason=reason or "move_section",
            activity_kind="doc.section_moved",
            activity_scope_kind="section",
            activity_scope_id=f"{doc.doc_key}#{anchor}",
            activity_payload={"anchor": anchor, "from": from_position, "to": position},
            activity_summary=(
                f"Document {doc.doc_key}: section {anchor} moved {from_position} → {position}"
            ),
        )
        session.flush()

    moved = SectionRepository(session).get(moving.row_id)
    assert moved is not None
    return SectionMove(moved, from_position, position, [r.anchor for r in rows])


#: Алфавит якоря секции — тот же, что оставляет ``markdown_parse.slugify``.
_ANCHOR_RE = re.compile(r"[\w-]+", re.UNICODE)


class SectionRename(NamedTuple):
    """Result of :func:`rename_section`. ``rewritten`` — ``doc_key#anchor`` of
    every section whose body was rewritten to follow the new anchor."""

    section: Section
    old_heading: str
    old_anchor: str
    rewritten: list[str]
    links: int


def rename_section(
    session: Session,
    *,
    project_id: ProjectId,
    document_id: int,
    anchor: str,
    heading: str,
    author: str,
    new_anchor: str | None = None,
    reason: str | None = None,
) -> SectionRename:
    """Change a section's heading and anchor; re-point links to it (DEBT-008).

    ``new_anchor`` defaults to the slug of ``heading`` — the same slug
    ``doc import`` gives a heading, so a later import of the projection
    lands on this section instead of creating an orphan. Pass it explicitly
    to keep a stable anchor while changing only the wording.

    The section row, body and SECTION history stay. Links to the old anchor
    in any document (``[[doc:KEY#a]]``, ``[x](path.md#a)``, ``[x](#a)``) are
    rewritten by the subscriber of ``doc_events.SectionAnchorChanged``
    (``link_service.anchor_cascade``, SVC-007), each changed section with
    its own SECTION revision. The rename itself is a DOCUMENT revision
    ``op="rename_section"``, by the precedent of :func:`delete_section`.

    Empty heading → ``ValidationError("DM-001")``; an anchor outside
    letters, digits, ``_`` and ``-`` → ``ValidationError("DM-004")``; a ``new_anchor`` already
    taken in the document → `SectionAlreadyExistsError`; unknown ``anchor`` →
    `SectionNotFoundError`. Same heading and anchor — no-op.
    """
    doc = _require_doc(session, document_id, project_id)
    if not heading.strip():
        raise validation.ValidationError("DM-001", "section heading must not be empty")
    sec = session.execute(
        select(SectionModel).where(
            SectionModel.document_id == document_id, SectionModel.anchor == anchor
        )
    ).scalar_one_or_none()
    if sec is None:
        raise SectionNotFoundError(f"section {doc.doc_key}#{anchor}")

    target_anchor = new_anchor or slugify(heading)
    # ai-review #208: якорь уходит в тела ЧУЖИХ документов как фрагмент ссылки
    # (`[[doc:K#a]]`, `[x](p.md#a)`). `]`, `)`, `#`, пробел или перевод строки
    # в нём — инъекция разметки в эти тела. Допустим ровно алфавит слага
    # импорта; пустой слаг (заголовок из одних символов) — та же ошибка.
    if not _ANCHOR_RE.fullmatch(target_anchor):
        raise validation.ValidationError(
            "DM-004",
            f"anchor {target_anchor!r} must be non-empty letters, digits, '_' or '-'",
            anchor=target_anchor,
        )
    old_heading = sec.heading
    if old_heading == heading and anchor == target_anchor:
        unchanged = SectionRepository(session).get(sec.row_id)
        assert unchanged is not None
        return SectionRename(unchanged, old_heading, anchor, [], 0)
    if target_anchor != anchor:
        taken = session.execute(
            select(SectionModel.row_id).where(
                SectionModel.document_id == document_id,
                SectionModel.anchor == target_anchor,
            )
        ).scalar_one_or_none()
        if taken is not None:
            raise SectionAlreadyExistsError(
                f"section {target_anchor!r} already exists in document {doc.doc_key}"
            )

    sec.heading = heading
    sec.anchor = target_anchor
    doc.last_updated = datetime.now(UTC)
    session.flush()
    activity_service.write_revision_and_emit_event(
        session,
        project_id=doc.project_id,
        entity_kind=EntityKind.DOCUMENT,
        entity_id=document_id,
        author=author,
        diff=json.dumps(
            {
                "op": "rename_section",
                "from": {"anchor": anchor, "heading": old_heading},
                "to": {"anchor": target_anchor, "heading": heading},
            },
            ensure_ascii=False,
        ),
        reason=reason or "rename_section",
        activity_kind="doc.section_renamed",
        activity_scope_kind="section",
        activity_scope_id=f"{doc.doc_key}#{target_anchor}",
        activity_payload={"old_anchor": anchor, "new_anchor": target_anchor},
        activity_summary=f"Document {doc.doc_key}: section {anchor} → {target_anchor}",
    )

    rewritten: list[str] = []
    links = 0
    if target_anchor != anchor:
        answers = doc_events.publish(
            doc_events.SectionAnchorChanged(
                session,
                project_id=doc.project_id,
                document_id=document_id,
                old_anchor=anchor,
                new_anchor=target_anchor,
                author=author,
                reason=reason,
            )
        )
        for answer in answers:
            if isinstance(answer, doc_events.Rewrites):
                rewritten.extend(answer.rewritten)
                links += answer.links
    session.flush()
    search_service.index_doc(session, project_id=doc.project_id, doc_key=doc.doc_key)
    renamed = SectionRepository(session).get(sec.row_id)
    assert renamed is not None
    return SectionRename(renamed, old_heading, anchor, rewritten, links)


def update_status(
    session: Session,
    *,
    project_id: ProjectId,
    document_id: int,
    new_status: DocumentStatus,
    author: str,
    reason: str | None = None,
) -> Document:
    """Promote/demote a document's lifecycle status — DRAFT → REVIEW → ACTIVE
    (and DEPRECATED). Writes a DOCUMENT revision capturing the transition.

    No-op when the new status equals the current one (no revision written).
    """
    doc = _require_doc(session, document_id, project_id)
    if doc.status == new_status:
        cached = DocumentRepository(session).get(document_id)
        assert cached is not None
        return cached

    old_status = doc.status
    doc.status = new_status
    doc.last_updated = datetime.now(UTC)
    session.flush()

    diff = json.dumps(
        {"op": "status", "from": old_status, "to": new_status.value}, ensure_ascii=False
    )
    rev.write(
        session,
        project_id=doc.project_id,
        entity_kind=EntityKind.DOCUMENT,
        entity_id=document_id,
        author=author,
        diff=diff,
        reason=reason or "status",
    )
    activity_service.emit_for_write(
        session,
        doc.project_id,
        "doc.status_changed",
        author,
        scope_kind="doc",
        scope_id=doc.doc_key,
        payload={"old_status": old_status, "new_status": new_status.value, "reason": reason},
        summary=f"Document {doc.doc_key}: {old_status} → {new_status.value}",
    )
    refreshed = DocumentRepository(session).get(document_id)
    assert refreshed is not None
    return refreshed


def accept(
    session: Session,
    *,
    project_id: ProjectId,
    document_id: int,
    author: str,
    reason: str | None = None,
) -> Document:
    """Promote DRAFT/REVIEW → ACTIVE (the COD-052 'accept' transition)."""
    return update_status(
        session,
        project_id=project_id,
        document_id=document_id,
        new_status=DocumentStatus.ACTIVE,
        author=author,
        reason=reason or "accept",
    )


#: Порядок грифов — тот же, что у редакции проекций (``projection_service``).
_SENSITIVITY_RANK: dict[str, int] = {
    Sensitivity.PUBLIC.value: 0,
    Sensitivity.INTERNAL.value: 1,
    Sensitivity.CONFIDENTIAL.value: 2,
    Sensitivity.RESTRICTED.value: 3,
}
#: Незнакомая метка — строже любой известной: сменить её может только человек.
_UNKNOWN_SENSITIVITY_RANK = 4


FieldChange = TypedDict("FieldChange", {"from": str | None, "to": str | None})


@final
class SectionRead(TypedDict):
    anchor: str
    heading: str
    level: int
    body: str
    content_hash: str
    head_revision_id: str | None


@final
class SectionMiss(TypedDict):
    """Структурный miss по PCA-938."""

    anchor: str
    found: bool
    hint: str
    available_anchors: list[str]
    related_tools: list[str]


class MetadataUpdate(NamedTuple):
    """Result of :func:`update_metadata`: the refreshed document and what moved.

    ``changes`` maps a field name to ``{"from": old, "to": new}``; it holds
    only fields whose value actually changed, so an empty dict means no-op.
    """

    document: Document
    changes: dict[str, FieldChange]
    #: Предупреждения для поверхности (CLO-046: «история остаётся на remote»).
    warnings: tuple[str, ...] = ()


def update_metadata(
    session: Session,
    *,
    project_id: ProjectId,
    document_id: int,
    author: str,
    title: str | None = None,
    type: DocumentType | None = None,
    owner: str | None = None,
    sensitivity: Sensitivity | None = None,
    preamble: str | None = None,
    reason: str | None = None,
    reindex: bool = True,
    allow_declassify: bool = False,
    touch: bool = True,
) -> MetadataUpdate:
    """Change title / type / owner / sensitivity / preamble of an existing doc (DEBT-004).

    Partial update: ``None`` leaves a field untouched. ``owner=""`` clears the
    owner. Status is not here — it has its own transition (:func:`update_status`).

    Before this a metadata change meant editing frontmatter in the file and
    running ``doc import`` — the file-first path agents must not take.

    The FM-002/FM-003 gate runs against the resulting record, so clearing the
    owner of an ACTIVE document is refused exactly as ``create`` would refuse it.
    No-op (no revision, no event) when nothing changes.

    Lowering ``sensitivity`` (say ``restricted`` → ``public``) un-redacts the
    document in projections for lower audiences (``projection_service``
    redaction), so it is refused with ``ValidationError("DM-003")`` unless
    ``allow_declassify=True``. ``author`` cannot carry that decision — it is a
    string the caller chooses; the surface does: the CLI, run by a human at a
    terminal, opts in, the MCP tool does not. Raising sensitivity is always
    allowed.

    ``touch=False`` keeps ``last_updated``: it dates the content, and a bulk
    repair of a derived field would make the whole corpus look fresh.
    """
    doc = _require_doc(session, document_id, project_id)
    if title is not None and not title.strip():
        raise validation.ValidationError("DM-001", "document title must not be empty")

    wanted: dict[str, str | None] = {}
    if title is not None:
        wanted["title"] = title
    if type is not None:
        wanted["type"] = type.value
    if owner is not None:
        wanted["owner"] = owner or None
    if sensitivity is not None:
        wanted["sensitivity"] = sensitivity.value
        if not allow_declassify and _SENSITIVITY_RANK[sensitivity.value] < _SENSITIVITY_RANK.get(
            doc.sensitivity, _UNKNOWN_SENSITIVITY_RANK
        ):
            raise validation.ValidationError(
                "DM-003",
                f"lowering sensitivity {doc.sensitivity} → {sensitivity.value} un-redacts "
                "the document; only a human may do it (CLI `doc update`)",
            )
        if (
            sync_registry.is_cleared(sensitivity.value)
            and not sync_registry.is_cleared(doc.sensitivity)
            and sync_withdraw.withdrawn_by_peer(session, doc.project_id, doc.uid)
        ):
            raise validation.ValidationError(
                "DM-005",
                "document was withdrawn by another replica (restricted, body cleared here); "
                "lowering it from this replica would ship empty sections — lower it where "
                "its text lives (CLO-046)",
            )
    if preamble is not None:
        wanted["preamble"] = preamble

    changes: dict[str, FieldChange] = {
        field: {"from": getattr(doc, field), "to": value}
        for field, value in wanted.items()
        if getattr(doc, field) != value
    }
    if not changes:
        unchanged = DocumentRepository(session).get(document_id)
        assert unchanged is not None
        return MetadataUpdate(unchanged, {})

    # FM-гейт смотрит на type/owner (при неизменных status и frontmatter):
    # правка одной преамбулы или заголовка не вправе упасть на чужом долге
    # документа — ACTIVE без owner завели до гейта (ai-review/code-review #209).
    if changes.keys() & {"type", "owner"}:
        _gate_frontmatter(
            type=type or doc.type,
            status=doc.status,
            owner=wanted.get("owner", doc.owner),
            frontmatter=doc.frontmatter_json,
        )
    for field, change in changes.items():
        setattr(doc, field, change["to"])
    if touch:
        doc.last_updated = datetime.now(UTC)
    session.flush()

    rev.write(
        session,
        project_id=doc.project_id,
        entity_kind=EntityKind.DOCUMENT,
        entity_id=document_id,
        author=author,
        diff=json.dumps({"op": "metadata", "changes": changes}, ensure_ascii=False),
        reason=reason or "metadata",
    )
    activity_service.emit_for_write(
        session,
        doc.project_id,
        "doc.metadata_updated",
        author,
        scope_kind="doc",
        scope_id=doc.doc_key,
        payload={"fields": sorted(changes), "reason": reason},
        summary=f"Document {doc.doc_key}: {', '.join(sorted(changes))} updated",
    )
    # Заголовок и преамбула попадают в поисковый индекс (ADO-211).
    if reindex and changes.keys() & {"title", "preamble"}:
        search_service.index_doc(session, project_id=doc.project_id, doc_key=doc.doc_key)
    refreshed = DocumentRepository(session).get(document_id)
    assert refreshed is not None
    return MetadataUpdate(refreshed, changes, _withdraw_warnings(session, doc, changes))


#: Предупреждение при повышении уехавшего документа до restricted (Q-015, CLO-046).
REMOTE_HISTORY_WARNING = (
    "история документа остаётся на remote: changeset'ы неизменяемы, на получателях "
    "документ отозван (restricted, тело очищено), но прежние версии лежат в истории"
)


def _withdraw_warnings(
    session: Session, doc: DocumentModel, changes: dict[str, FieldChange]
) -> tuple[str, ...]:
    """Предупреждение, если правка отзывает уже уехавший документ (решение 20 реестра)."""
    change = changes.get("sensitivity")
    if change is None:
        return ()
    if not sync_registry.is_cleared(change["from"]) or sync_registry.is_cleared(change["to"]):
        return ()
    if not sync_capture.document_shipped(session, doc.project_id, doc.uid):
        return ()
    return (REMOTE_HISTORY_WARNING,)


def rename(
    session: Session,
    *,
    project_id: ProjectId,
    document_id: int,
    new_doc_key: str,
    author: str,
    new_path: str | None = None,
    reason: str | None = None,
    cascade_links: bool = True,
) -> Document:
    """Change `doc_key` / `path`; writes a DOCUMENT revision.

    When `cascade_links=True` (default), publishes `doc_events.DocumentRenamed`;
    its subscriber (`link_service.rename_cascade`, SVC-007) runs inside the
    same transaction to update incoming `link.to_doc_key` rows and rewrite
    canonical refs in section bodies. Pass `cascade_links=False`
    only when the caller will run the cascade later (e.g. bulk import).
    """
    doc = _require_doc(session, document_id, project_id)
    old_key = doc.doc_key
    old_path = doc.path
    target_path = new_path or f"{new_doc_key}.md"
    validation.validate_doc_path(target_path)

    if old_key == new_doc_key and old_path == target_path:
        no_change = DocumentRepository(session).get(document_id)
        assert no_change is not None
        return no_change

    doc.doc_key = new_doc_key
    doc.path = target_path
    doc.last_updated = datetime.now(UTC)
    session.flush()

    diff = json.dumps(
        {
            "op": "rename",
            "from": {"doc_key": old_key, "path": old_path},
            "to": {"doc_key": new_doc_key, "path": target_path},
        },
        ensure_ascii=False,
    )
    rev.write(
        session,
        project_id=doc.project_id,
        entity_kind=EntityKind.DOCUMENT,
        entity_id=document_id,
        author=author,
        diff=diff,
        reason=reason or "rename",
    )
    activity_service.emit_for_write(
        session,
        doc.project_id,
        "doc.renamed",
        author,
        scope_kind="doc",
        scope_id=new_doc_key,
        payload={
            "old_doc_key": old_key,
            "old_path": old_path,
            "new_doc_key": new_doc_key,
            "new_path": target_path,
        },
        summary=f"Document {old_key} renamed to {new_doc_key}",
    )

    path_changed = old_path != target_path
    if cascade_links and (old_key != new_doc_key or path_changed):
        doc_events.publish(
            doc_events.DocumentRenamed(
                session,
                project_id=doc.project_id,
                old_doc_key=old_key,
                new_doc_key=new_doc_key,
                author=author,
                reason=reason,
                path_map={old_path: target_path} if path_changed else None,
            )
        )

    # ADO-211: индекс ключуется по doc_key — без этого поиск отдавал бы старый
    # ref, которого больше нет, а по новому ключу не находил ничего. Смена
    # одного лишь пути индексируемое (заголовок, преамбула, секции) не трогает.
    if old_key != new_doc_key:
        search_service.unindex_doc(session, project_id=doc.project_id, doc_key=old_key)
        search_service.index_doc(session, project_id=doc.project_id, doc_key=new_doc_key)
    refreshed = DocumentRepository(session).get(document_id)
    assert refreshed is not None
    return refreshed


def _section_count(session: Session, document_id: int) -> int:
    return int(
        session.execute(
            select(func.count())
            .select_from(SectionModel)
            .where(SectionModel.document_id == document_id)
        ).scalar_one()
    )


def delete(
    session: Session,
    *,
    project_id: ProjectId,
    doc_key: str,
    author: str,
    reason: str | None = None,
) -> DeleteResult:
    """Delete a document and its derived rows from the DB.

    Cascades (same transaction):
      - document row
      - all section rows
      - link rows belonging to those sections
      - document_tag / doc_comment rows (DB FK CASCADE)
      - FTS db_search_idx row for this document

    Does NOT touch: revision rows (append-only audit), activity events.
    Emits one ``doc.deleted`` activity event with the section count.
    """
    doc = session.execute(
        select(DocumentModel).where(
            DocumentModel.project_id == project_id,
            DocumentModel.doc_key == doc_key,
        )
    ).scalar_one_or_none()
    if doc is None:
        raise DocumentNotFoundError(f"document {doc_key!r}")

    section_count = _section_count(session, doc.row_id)

    search_service.delete_doc(session, project_id=project_id, doc_key=doc_key)

    activity_service.emit_for_write(
        session,
        project_id,
        "doc.deleted",
        author,
        scope_kind="doc",
        scope_id=doc_key,
        # ACU-003: `path` — единственная память о файле проекции после
        # удаления строки: по ней куратор убирает файл из своей sync-ветки.
        payload={
            "doc_key": doc_key,
            "path": doc.path,
            "section_count": section_count,
            "reason": reason,
        },
        summary=f"Document {doc_key} deleted ({section_count} section(s))",
    )

    for sec_uid, sec_anchor in session.execute(
        select(SectionModel.uid, SectionModel.anchor).where(SectionModel.document_id == doc.row_id)
    ).all():
        entity_events.publish_deleted(
            session,
            project_id,
            RefKind.SECTION,
            sec_uid,
            key=f"{doc_key}#{sec_anchor}",
            author=author,
        )
    entity_events.publish_deleted(
        session, project_id, RefKind.DOCUMENT, doc.uid, key=doc_key, author=author
    )
    session.delete(doc)
    session.flush()

    return DeleteResult(
        doc_key=doc.doc_key,
        title=doc.title,
        section_count=section_count,
    )


def list_delete_candidates(
    session: Session,
    *,
    project_id: ProjectId,
    path_glob: str | None = None,
    doc_type: str | None = None,
) -> list[DeleteResult]:
    """Return documents matching optional path glob and/or type filter.

    ``path_glob`` supports ``**`` (e.g. ``'experiments/**'``) via
    ``pathlib.PurePath.match``.
    """
    docs = DocumentRepository(session).list_for_project(project_id)
    results: list[DeleteResult] = []
    for d in docs:
        if path_glob is not None and not PurePath(d.path).match(path_glob):
            continue
        if doc_type is not None and str(d.type) != doc_type:
            continue
        assert d.row_id is not None
        results.append(
            DeleteResult(
                doc_key=d.doc_key,
                title=d.title,
                section_count=_section_count(session, d.row_id),
            )
        )
    return sorted(results, key=lambda r: r.doc_key)
