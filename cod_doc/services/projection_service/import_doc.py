"""import_document — read a projection file, apply markdown changes back to DB.

Module name `import_doc` (not `import`) — Python keyword conflict.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.infra.models import DocumentModel
from cod_doc.infra.repositories import DocumentRepository

from ._safety import _sha256

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.import_service import ImportReport


def import_document(
    session: Session,
    project_id: ProjectId,
    file_path: Path,
    *,
    author: str,
    root_path: Path,
    replace: bool = False,
    force: bool = False,
) -> ImportReport | None:
    """Read a projection file and apply its markdown/frontmatter to the DB.

    If no Document with this path exists in the project, returns `None`.

    Returns an :class:`~cod_doc.services.import_service.ImportReport`:
    `report.document` is the refreshed row, `report.warnings` lists every
    frontmatter value the enums could not store as written (ADO-015), and
    `report.orphan_sections` names the sections the DB carries that this file
    no longer has (ADO-213).

    `replace=True` makes the file the whole body: those orphans are deleted
    and the DB order is brought to the file's. The default leaves them in
    place and only reports them — a partial file must not silently cost a
    section.

    ADO-213: `replace=True` against a file that parses to no sections at all
    (a truncated write, a zero-byte file) raises
    `import_service.ReplaceWouldEmptyError` instead of emptying the document;
    `force=True` goes through.

    The accepted file hash is stored as `content_sha256_head`, while
    `projection_hash` is updated to the DB-rendered markdown hash after import.
    This keeps drift detection honest even before renderer output is perfectly
    byte-for-byte round-trip-compatible with human-authored markdown.
    """
    rel_path = str(file_path.relative_to(root_path))
    stmt = select(DocumentModel).where(
        DocumentModel.project_id == project_id,
        DocumentModel.path == rel_path,
    )
    model = session.execute(stmt).scalar_one_or_none()
    if model is None:
        return None

    content = file_path.read_text(encoding="utf-8")
    file_hash = _sha256(content)

    from cod_doc.services import import_service

    report = import_service.import_or_update_markdown(
        session,
        project_id=project_id,
        doc_key=model.doc_key,
        raw_markdown=content,
        fallback_title=model.title,
        author=author,
        reason="projection import",
        source_sha256=file_hash,
        replace=replace,
        force=force,
    )
    session.flush()
    assert report.document.row_id is not None
    refreshed = session.get(DocumentModel, report.document.row_id)
    assert refreshed is not None
    report.document = DocumentRepository(session)._to_domain(refreshed)
    return report
