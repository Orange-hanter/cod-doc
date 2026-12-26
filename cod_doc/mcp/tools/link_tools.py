"""MCP tools: link.* — document link operations (COD-032)."""

from __future__ import annotations

from typing import TYPE_CHECKING, NotRequired, TypedDict

from pydantic import TypeAdapter

from cod_doc.mcp.tools._db import require_project_id, session_factory
from cod_doc.services.link_service.semantic import SuggestionPayload

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


class LinkPayload(TypedDict):
    raw: str
    kind: str
    resolved: bool
    to_doc_key: str | None
    to_task_id: str | None
    to_story_id: str | None
    broken_reason: str | None


class LinkSyncPayload(TypedDict):
    doc_key: str
    anchor: str
    synced: int
    dry_run: NotRequired[bool]
    idempotent_replay: NotRequired[bool]


class LinkVerifyPayload(TypedDict):
    doc_key: str
    anchor: str
    ok: int
    broken: int
    skipped: int


#: Повтор по idempotency_key приходит из кэша нетипизированным.
_REPLAY: TypeAdapter[LinkSyncPayload] = TypeAdapter(LinkSyncPayload)


def _resolve_section_id(session: Session, project_id: ProjectId, doc_key: str, anchor: str) -> int:
    from sqlalchemy import select

    from cod_doc.infra.models import DocumentModel, SectionModel

    doc_row = session.execute(
        select(DocumentModel.row_id).where(
            DocumentModel.project_id == project_id,
            DocumentModel.doc_key == doc_key,
        )
    ).scalar_one_or_none()
    if doc_row is None:
        raise ValueError(f"Document '{doc_key}' not found.")

    sec_row = session.execute(
        select(SectionModel.row_id).where(
            SectionModel.document_id == doc_row,
            SectionModel.anchor == anchor,
        )
    ).scalar_one_or_none()
    if sec_row is None:
        raise ValueError(f"Section '{doc_key}#{anchor}' not found.")
    return int(sec_row)


def register(mcp: FastMCP) -> None:
    """Register link.* tools on the given FastMCP instance."""

    @mcp.tool(name="link_list")
    def link_list(
        project: str,
        doc_key: str,
        anchor: str | None = None,
    ) -> list[LinkPayload]:
        """List links in a document (all sections) or a single section (anchor=<anchor>).
        Returns resolved/broken status, target, and kind for each link.
        """
        from sqlalchemy import select

        from cod_doc.infra.db import transactional
        from cod_doc.infra.models import DocumentModel, SectionModel
        from cod_doc.services import link_service

        sf, _ = session_factory(project)
        links = []
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            doc_row = session.execute(
                select(DocumentModel.row_id).where(
                    DocumentModel.project_id == project_id,
                    DocumentModel.doc_key == doc_key,
                )
            ).scalar_one_or_none()
            if doc_row is None:
                raise ValueError(f"Document '{doc_key}' not found.")

            if anchor:
                sec_id = _resolve_section_id(session, project_id, doc_key, anchor)
                links = link_service.list_for_section(session, sec_id)
            else:
                sec_ids = (
                    session.execute(
                        select(SectionModel.row_id).where(SectionModel.document_id == doc_row)
                    )
                    .scalars()
                    .all()
                )
                for sid in sec_ids:
                    links.extend(link_service.list_for_section(session, int(sid)))

        return [
            {
                "raw": lk.raw,
                "kind": lk.kind.value,
                "resolved": lk.resolved,
                "to_doc_key": lk.to_doc_key,
                "to_task_id": lk.to_task_id,
                "to_story_id": lk.to_story_id,
                "broken_reason": lk.broken_reason,
            }
            for lk in links
        ]

    @mcp.tool(name="link_sync")
    def link_sync(
        project: str,
        doc_key: str,
        anchor: str,
        dry_run: bool = False,
        idempotency_key: str | None = None,
    ) -> LinkSyncPayload:
        """Re-parse section body and sync link rows. Returns count of synced links."""
        from cod_doc.infra.db import transactional
        from cod_doc.mcp.tools import _idempotency
        from cod_doc.services import link_service

        cached = _idempotency.check("link_sync", idempotency_key)
        if cached is not None:
            return _REPLAY.validate_python({**cached, "idempotent_replay": True})

        sf, _ = session_factory(project)
        with transactional(sf, commit=not dry_run) as session:
            project_id = require_project_id(session, project)
            sec_id = _resolve_section_id(session, project_id, doc_key, anchor)
            links = link_service.sync_section(session, sec_id)
        out: LinkSyncPayload = {"doc_key": doc_key, "anchor": anchor, "synced": len(links)}
        if dry_run:
            out["dry_run"] = True
        else:
            _idempotency.store("link_sync", idempotency_key, {**out})
        return out

    @mcp.tool(name="link_verify")
    def link_verify(project: str, doc_key: str, anchor: str) -> LinkVerifyPayload:
        """Verify link resolution for a section. Returns ok/broken/skipped counts.
        broken > 0 indicates broken references that need attention.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import link_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            sec_id = _resolve_section_id(session, project_id, doc_key, anchor)
            report = link_service.verify_section(session, sec_id)
        return {
            "doc_key": doc_key,
            "anchor": anchor,
            "ok": report.ok,
            "broken": report.broken,
            "skipped": report.skipped,
        }

    @mcp.tool(name="link_suggest_for_section")
    def link_suggest_for_section(
        project: str,
        doc_key: str,
        anchor: str,
        dry_run: bool = True,
    ) -> list[SuggestionPayload]:
        """PCA-422: Generate semantic link suggestions for one section.

        Uses the ChromaDB embedding index to find candidate link targets.
        When dry_run=True (default) suggestions are returned but not stored.
        Set dry_run=False to persist them in the link_suggestion table.
        """
        from cod_doc.config import Config
        from cod_doc.infra.db import transactional
        from cod_doc.services.link_service import semantic

        cfg = Config.load()
        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            sec_id = _resolve_section_id(session, project_id, doc_key, anchor)
            return semantic.suggest_for_section(
                session, sec_id, cfg, project_id=project_id, dry_run=dry_run
            )
