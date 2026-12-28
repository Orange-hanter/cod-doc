"""Semantic link-suggestion engine (PCA-422).

Uses the existing ChromaDB index (file-level embeddings, built by
``cod_doc.core.reindex``) to find candidate link targets for sections
that have no outgoing links, then stores suggestions in ``link_suggestion``.

Algorithm (per proposal 15 §2.3.2):
1. Query top-K similar docs from ChromaDB using section body as query text.
2. Map each hit (file path) to a Document in the DB.
3. Rerank by lexical signals (+title-mention, +doc_key-mention).
4. Filter by similarity threshold (default 0.78).
5. Upsert top-N suggestions into ``link_suggestion`` (idempotent).

Design constraints:
- No new embedding stack — reuses ``reindex.get_collection()``.
- Suggestions are *never* written to the ``link`` table automatically.
- Running the suggester multiple times is safe (upsert on triple key).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, TypedDict

from cod_doc.domain.entities import SuggestionState

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement
    from sqlalchemy.orm import Session

    from cod_doc.config import Config
    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonObject
    from cod_doc.infra.models.documents import DocumentModel

log = logging.getLogger("cod_doc.services.link_service.semantic")

DEFAULT_THRESHOLD = 0.78
DEFAULT_K = 20  # candidates from ChromaDB
_QUERY_CHARS = 4096  # section text sent to the embedder
DEFAULT_TOP_N = 5  # suggestions stored per section
#: Автор автопринятия ``apply_above``: решение принимает порог, а не человек.
AUTO_ACCEPT_AUTHOR = "system:link-suggest"


class Evidence(TypedDict):
    base_score: float
    final_score: float
    path: str


class SuggestionPayload(TypedDict):
    """Подсказка, как её вернул расчёт: строки в БД может ещё не быть."""

    from_section_id: int
    to_doc_key: str
    to_section_id: int | None
    score: float
    evidence: Evidence


class SuggestionRow(TypedDict):
    row_id: int
    from_section_id: int
    to_doc_key: str
    to_section_id: int | None
    score: float


class SuggestionStateRow(SuggestionRow):
    state: str


class SuggestionListRow(SuggestionRow):
    evidence: JsonObject
    state: str
    created_at: str | None


class BackfillCounts(TypedDict):
    sections_processed: int
    suggestions_created: int
    suggestions_skipped: int
    errors: list[str]


@dataclass
class SuggestionResult:
    """Summary returned by backfill_project."""

    sections_processed: int = 0
    suggestions_created: int = 0
    suggestions_skipped: int = 0
    errors: list[str] = field(default_factory=list)

    def to_dict(self) -> BackfillCounts:
        return {
            "sections_processed": self.sections_processed,
            "suggestions_created": self.suggestions_created,
            "suggestions_skipped": self.suggestions_skipped,
            "errors": self.errors,
        }


def _rerank_score(
    base_score: float,
    section_body: str,
    candidate_title: str,
    candidate_doc_key: str,
) -> float:
    """Apply lexical bonuses from proposal 15 §2.3.2."""
    body_lower = section_body.lower()
    title_lower = candidate_title.lower()
    key_lower = candidate_doc_key.lower()

    score = base_score
    if title_lower and title_lower in body_lower:
        score += 0.10
    if key_lower and key_lower in body_lower:
        score += 0.15
    return min(score, 1.0)


def _upsert_suggestion(
    session: Session,
    *,
    from_section_id: int,
    to_doc_key: str,
    to_section_id: int | None,
    score: float,
    evidence: Evidence,
) -> bool:
    """Insert or update a suggestion row.  Returns True if created, False if updated."""
    from sqlalchemy import select

    from cod_doc.infra.models.link_suggestions import LinkSuggestionModel

    now = datetime.now(UTC)
    stmt = select(LinkSuggestionModel).where(
        LinkSuggestionModel.from_section_id == from_section_id,
        LinkSuggestionModel.to_doc_key == to_doc_key,
        LinkSuggestionModel.to_section_id == to_section_id,
    )
    existing = session.execute(stmt).scalar_one_or_none()
    if existing is not None:
        # Only update if score improved; never overwrite accepted/rejected state.
        # ORM, а не bulk update: решение (state) — authored-колонка, и гейт
        # CLO-008 запрещает bulk-запись в таблицу с authored-колонками.
        if existing.state == "pending" and score > existing.score:
            existing.score = score
            existing.evidence = json.dumps(evidence, ensure_ascii=False)
            existing.updated_at = now
        return False  # not a new row

    session.add(
        LinkSuggestionModel(
            from_section_id=from_section_id,
            to_doc_key=to_doc_key,
            to_section_id=to_section_id,
            score=score,
            evidence=json.dumps(evidence, ensure_ascii=False),
            state="pending",
            created_at=now,
            updated_at=now,
        )
    )
    return True


def _rejected_keys(session: Session, from_section_id: int) -> set[tuple[str, int | None]]:
    """Ключи ``(to_doc_key, to_section_id)`` отклонённых подсказок секции-источника.

    Ключ решения — ``(секция-источник, to_doc_key, секция-цель | NULL)``, тот же,
    из которого реестр синхронизации собирает uid решения (Q-017): на любой
    реплике пересчёт находит решение, сделанное на другой.
    """
    from sqlalchemy import select

    from cod_doc.infra.models.link_suggestions import LinkSuggestionModel

    rows = session.execute(
        select(LinkSuggestionModel.to_doc_key, LinkSuggestionModel.to_section_id).where(
            LinkSuggestionModel.from_section_id == from_section_id,
            LinkSuggestionModel.state == "rejected",
        )
    )
    return {(doc_key, target) for doc_key, target in rows}


def _document_for_path(
    session: Session, project_id: ProjectId, rel_path: str
) -> DocumentModel | None:
    """Документ файла: по пути, затем по ключу — нынешнему и прежнему, без ``docs/`` (WRK-005)."""
    from sqlalchemy import or_, select

    from cod_doc.infra.models.documents import DocumentModel

    key = rel_path.removesuffix(".md")
    keys = [key, key.removeprefix("docs/")]
    found = session.scalars(
        select(DocumentModel).where(
            DocumentModel.project_id == project_id,
            or_(DocumentModel.path == rel_path, DocumentModel.doc_key.in_(keys)),
        )
    ).all()
    return min(
        found,
        key=lambda d: (d.path != rel_path, keys.index(d.doc_key) if d.doc_key in keys else 0),
        default=None,
    )


def suggest_for_section(
    session: Session,
    section_id: int,
    config: Config,
    *,
    project_id: ProjectId,
    k: int = DEFAULT_K,
    threshold: float = DEFAULT_THRESHOLD,
    top_n: int = DEFAULT_TOP_N,
    dry_run: bool = False,
) -> list[SuggestionPayload]:
    """Generate semantic link suggestions for one section.

    Секция документа чужого проекта — пустой результат, ничего не пишется
    (AFT-024): ``section_id`` сквозной на всю hub-БД. Секция документа, закрытого от
    модели, — тоже: искать по ней значит отдать её текст эмбеддеру.

    Returns a list of suggestion dicts (regardless of *dry_run*).
    When *dry_run* is False, suggestions are upserted into ``link_suggestion``.
    """

    from cod_doc.core import reindex as _reindex
    from cod_doc.core.embeddings import settings_from_config
    from cod_doc.infra.models.documents import DocumentModel, SectionModel
    from cod_doc.services import doc_privacy, llm_privacy, project_root

    # 1. Load section body
    sec = session.get(SectionModel, section_id)
    if sec is None or not sec.body:
        return []

    # Get the parent document to know the project context
    doc = session.get(DocumentModel, sec.document_id)
    if doc is None or doc.project_id != project_id:
        return []

    # Текст секции уходит эмбеддеру: закрытый документ не идёт, секреты — под маской,
    # и маска до обрезки (DEBT-103).
    policy = doc_privacy.policy_for(session, project_id, config)
    if doc_privacy.refusal(session, doc, policy):
        return []
    query = llm_privacy.mask(policy, sec.body).text[:_QUERY_CHARS]

    root = project_root.of(session, project_id)
    if root is None:
        return []  # записи индекса принадлежат корню: без него своих не отобрать

    # 2. Query ChromaDB
    try:
        collection = _reindex.get_collection(config.chroma_path, settings_from_config(config))
        # PCA-930: explicit check — querying an empty collection raises an error.
        if collection.count() == 0:
            log.info(
                "ChromaDB collection is empty — run 'cod-doc reindex' before suggest. "
                "section_id=%s skipped.",
                section_id,
            )
            return []
        results = collection.query(
            query_texts=[query],
            # Путь хита ищется среди документов этого проекта: чужой файл с тем же путём
            # дал бы ссылку на документ с другим текстом.
            where={"project": str(root)},
            n_results=min(k, max(1, collection.count())),
            include=["documents", "metadatas", "distances"],
        )
    except Exception as exc:
        log.warning("ChromaDB query failed for section_id=%s: %s", section_id, exc)
        return []

    hits_docs = (results.get("documents") or [[]])[0]
    hits_metas = (results.get("metadatas") or [[]])[0]
    hits_distances = (results.get("distances") or [[]])[0]

    # 3. Resolve file paths → Document in DB, rerank, filter
    suggestions: list[SuggestionPayload] = []
    seen_doc_keys: set[str] = set()

    for _snippet, meta, dist in zip(hits_docs, hits_metas, hits_distances, strict=False):
        base_score = round(1.0 - dist, 4)
        if base_score < threshold:
            continue

        rel_path = str(meta.get("path") or "")
        if not rel_path:
            continue

        cand_doc = _document_for_path(session, doc.project_id, rel_path)
        # Skip self
        if cand_doc is None or cand_doc.doc_key == doc.doc_key:
            continue
        if cand_doc.doc_key in seen_doc_keys:
            continue
        seen_doc_keys.add(cand_doc.doc_key)

        reranked = _rerank_score(base_score, sec.body, cand_doc.title or "", cand_doc.doc_key)
        if reranked < threshold:
            continue

        evidence: Evidence = {
            "base_score": base_score,
            "final_score": reranked,
            "path": rel_path,
        }
        suggestions.append(
            {
                "from_section_id": section_id,
                "to_doc_key": cand_doc.doc_key,
                "to_section_id": None,
                "score": reranked,
                "evidence": evidence,
            }
        )

    # 4. Решения по ключу (Q-017, CLO-025): отклонённая подсказка — человеком
    # на этой реплике или приехавшая pull'ом — не всплывает снова и не
    # занимает место в top_n. Принятая остаётся: её строку пересчёт не трогает.
    rejected = _rejected_keys(session, section_id)
    suggestions = [s for s in suggestions if (s["to_doc_key"], s["to_section_id"]) not in rejected]

    # 5. Sort and cap
    suggestions.sort(key=lambda s: s["score"], reverse=True)
    suggestions = suggestions[:top_n]

    # 6. Persist
    if not dry_run:
        for s in suggestions:
            _upsert_suggestion(
                session,
                from_section_id=s["from_section_id"],
                to_doc_key=s["to_doc_key"],
                to_section_id=s["to_section_id"],
                score=s["score"],
                evidence=s["evidence"],
            )

    return suggestions


def backfill_project(
    session: Session,
    project_id: ProjectId,
    config: Config,
    *,
    apply_above: float | None = None,
    dry_run: bool = False,
    threshold: float = DEFAULT_THRESHOLD,
    k: int = DEFAULT_K,
    top_n: int = DEFAULT_TOP_N,
) -> SuggestionResult:
    """Run semantic suggestion for every section of the project.

    When *apply_above* is set, suggestions scoring above that value
    are automatically accepted (state → 'accepted') after being stored.
    When *dry_run* is True, nothing is written to the DB.
    """
    from sqlalchemy import select

    from cod_doc.infra.models.documents import DocumentModel, SectionModel

    result = SuggestionResult()

    # Collect all section IDs for the project in a stable order
    stmt = (
        select(SectionModel.row_id)
        .join(DocumentModel, DocumentModel.row_id == SectionModel.document_id)
        .where(DocumentModel.project_id == project_id)
        .order_by(SectionModel.row_id)
    )
    section_ids = [row[0] for row in session.execute(stmt)]

    for sid in section_ids:
        result.sections_processed += 1
        try:
            suggs = suggest_for_section(
                session,
                sid,
                config,
                project_id=project_id,
                k=k,
                threshold=threshold,
                top_n=top_n,
                dry_run=dry_run,
            )
            created = len(suggs)
            result.suggestions_created += created

            if not dry_run and apply_above is not None and suggs:
                _auto_accept_above(session, sid, apply_above)

        except Exception as exc:
            result.errors.append(f"section {sid}: {exc}")
            log.warning("suggest_for_section failed for section_id=%s: %s", sid, exc)

    return result


def _auto_accept_above(session: Session, from_section_id: int, threshold: float) -> None:
    """Accept pending suggestions with score > threshold for a section.

    ORM-присваивание, а не bulk ``update``: принятая подсказка — authored
    решение (Q-017), и операцию в ``sync_op`` пишет хук захвата (CLO-007).
    """
    from sqlalchemy import select

    from cod_doc.infra import sync_capture
    from cod_doc.infra.models.link_suggestions import LinkSuggestionModel

    rows = session.scalars(
        select(LinkSuggestionModel).where(
            LinkSuggestionModel.from_section_id == from_section_id,
            LinkSuggestionModel.state == "pending",
            LinkSuggestionModel.score > threshold,
        )
    ).all()
    if not rows:
        return
    sync_capture.set_author(session, AUTO_ACCEPT_AUTHOR)
    now = datetime.now(UTC)
    for row in rows:
        row.state = SuggestionState.ACCEPTED
        row.updated_at = now


def _in_project(project_id: ProjectId) -> ColumnElement[bool]:
    """Условие «предложение принадлежит проекту»: через секцию-источник и её документ.

    У ``link_suggestion`` нет своего ``project_id``, а ``row_id`` сквозной на
    всю hub-БД — без этого условия предложение соседа читалось и меняло
    состояние перебором id (AFT-024).
    """
    from sqlalchemy import select

    from cod_doc.infra.models.documents import DocumentModel, SectionModel
    from cod_doc.infra.models.link_suggestions import LinkSuggestionModel

    owned_sections = (
        select(SectionModel.row_id)
        .join(DocumentModel, DocumentModel.row_id == SectionModel.document_id)
        .where(DocumentModel.project_id == project_id)
    )
    return LinkSuggestionModel.from_section_id.in_(owned_sections)


def list_suggestions(
    session: Session,
    *,
    project_id: ProjectId,
    from_section_id: int | None = None,
    state: str = "pending",
    limit: int = 100,
) -> list[SuggestionListRow]:
    """Return suggestion rows of the project as plain dicts (AFT-024: скоуп обязателен)."""
    from sqlalchemy import select

    from cod_doc.infra.models.link_suggestions import LinkSuggestionModel

    stmt = select(LinkSuggestionModel).where(
        LinkSuggestionModel.state == state, _in_project(project_id)
    )
    if from_section_id is not None:
        stmt = stmt.where(LinkSuggestionModel.from_section_id == from_section_id)
    stmt = stmt.order_by(LinkSuggestionModel.score.desc()).limit(limit)

    rows = session.execute(stmt).scalars().all()
    return [
        {
            "row_id": r.row_id,
            "from_section_id": r.from_section_id,
            "to_doc_key": r.to_doc_key,
            "to_section_id": r.to_section_id,
            "score": r.score,
            "evidence": json.loads(r.evidence) if r.evidence else {},
            "state": r.state,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


def list_suggestions_for_document(
    session: Session,
    *,
    project_id: ProjectId,
    document_id: int,
    state: str = "pending",
) -> list[SuggestionRow]:
    """Return suggestion rows grouped per section for a single document.

    Each row carries ``section_id`` so the caller can group by section.
    Used by the web doc-show page to render the «Suggested links» panel.
    """
    from sqlalchemy import select

    from cod_doc.infra.models.documents import SectionModel
    from cod_doc.infra.models.link_suggestions import LinkSuggestionModel

    sec_ids = (
        session.execute(select(SectionModel.row_id).where(SectionModel.document_id == document_id))
        .scalars()
        .all()
    )
    if not sec_ids:
        return []

    rows = (
        session.execute(
            select(LinkSuggestionModel)
            .where(
                LinkSuggestionModel.from_section_id.in_(sec_ids),
                LinkSuggestionModel.state == state,
                # project_id в сигнатуре был, но не применялся: document_id
                # соседа отдавал его предложения (AFT-024).
                _in_project(project_id),
            )
            .order_by(
                LinkSuggestionModel.from_section_id,
                LinkSuggestionModel.score.desc(),
            )
        )
        .scalars()
        .all()
    )

    return [
        {
            "row_id": r.row_id,
            "from_section_id": r.from_section_id,
            "to_doc_key": r.to_doc_key,
            "to_section_id": r.to_section_id,
            "score": r.score,
        }
        for r in rows
    ]


def get_suggestion(
    session: Session, row_id: int, *, project_id: ProjectId
) -> SuggestionStateRow | None:
    """Return a single suggestion row as a plain dict, or None.

    Предложение чужого проекта — None, как несуществующее (AFT-024).
    """
    from sqlalchemy import select

    from cod_doc.infra.models.link_suggestions import LinkSuggestionModel

    r = session.execute(
        select(LinkSuggestionModel).where(
            LinkSuggestionModel.row_id == row_id, _in_project(project_id)
        )
    ).scalar_one_or_none()
    if r is None:
        return None
    return {
        "row_id": r.row_id,
        "from_section_id": r.from_section_id,
        "to_doc_key": r.to_doc_key,
        "to_section_id": r.to_section_id,
        "score": r.score,
        "state": r.state,
    }


def update_suggestion_state(
    session: Session,
    row_id: int,
    new_state: str,
    *,
    project_id: ProjectId,
    author: str,
) -> bool:
    """Change state of a suggestion (pending → accepted | rejected).  Returns True if found.

    Предложение чужого проекта — False, как несуществующее (AFT-024): иначе
    отклонить или принять его можно было бы перебором ``row_id``.

    Решение — authored (Q-017): пишется ORM-присваиванием, операцию в
    ``sync_op`` от имени ``author`` оставляет хук захвата (CLO-007).
    """
    from sqlalchemy import select

    from cod_doc.infra import sync_capture
    from cod_doc.infra.models.link_suggestions import LinkSuggestionModel

    if new_state not in ("accepted", "rejected", "pending"):
        raise ValueError(f"Invalid state: {new_state!r}")

    # Скоуп — в том же запросе, что находит строку: меняем ровно ту, что
    # принадлежит проекту.
    row = session.scalars(
        select(LinkSuggestionModel).where(
            LinkSuggestionModel.row_id == row_id, _in_project(project_id)
        )
    ).one_or_none()
    if row is None:
        return False
    sync_capture.set_author(session, author)
    row.state = SuggestionState(new_state)
    row.updated_at = datetime.now(UTC)
    return True
