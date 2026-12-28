"""Pydantic-схемы для REST API v1 (SYM-006C)."""

from __future__ import annotations

from pydantic import BaseModel

from cod_doc.domain.entities import ContextDepth, ContextTargetKind, SearchScope
from cod_doc.domain.json_types import JsonValue
from cod_doc.services.context_types import (
    ContextCore,
    ContextHints,
    ContextMetaPayload,
    ContextRelated,
    TargetSummary,
)
from cod_doc.services.search_service import SearchHitPayload

# ── Projects ──────────────────────────────────────────────────────────────────


class ProjectListResponse(BaseModel):
    projects: list[str]


# ── Findings ingest ───────────────────────────────────────────────────────────

__all__ = [
    "ContextDepth",
    "ContextResponse",
    "ContextTargetKind",
    "FindingIngestRequest",
    "FindingIngestResponse",
    "ProjectListResponse",
    "SearchResponse",
    "SearchScope",
]


class FindingIngestRequest(BaseModel):
    """Ingest внешнего export'а findings через именованный адаптер.

    ``adapter`` — ключ из ``INGEST_ADAPTERS`` (``ai_review``,
    ``zairgrush_findings``, ``zairgrush_tasks``). ``export`` — сырой JSON
    export'а, который парсит адаптер (для ``ai_review`` обязателен
    ``export.version == 1``).
    """

    adapter: str
    export: dict[str, JsonValue]
    dry_run: bool = False


class FindingIngestResponse(BaseModel):
    adapter: str
    source_run_id: str
    total: int
    created: int
    updated: int
    dry_run: bool


# ── Context ───────────────────────────────────────────────────────────────────


class ContextResponse(BaseModel):
    target_summary: TargetSummary
    core: ContextCore
    related: ContextRelated
    hints: ContextHints
    meta: ContextMetaPayload


# ── Search ────────────────────────────────────────────────────────────────────


class SearchResponse(BaseModel):
    query: str
    total: int
    by_kind: dict[str, list[SearchHitPayload]]
