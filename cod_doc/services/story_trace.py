"""След реализации истории: L2 пакета ``context_get(story)`` (COR-005, RFC 43 §3.3, §9).

Три слота собираются по задачам истории (``story_context.story_tasks``) — по всем, а не
по тем, что влезли в бюджет L1:

- ``adrs`` — ADR задач, ``why="adr:via_task:<task_id>"``;
- ``commits`` — коммиты задач, свежие первыми, ``why="commit:<task_id>"``;
- ``documents`` — документы задач (``task_document``), ``why="doc:via_task:<task_id>"``.

ADR или коммит нескольких задач идёт одной записью, ``why`` называет первую по порядку
пакета. Бюджет накладывает ``context_service``: L2 кладётся целиком или никак.

Источников коммита два: ``commit_link`` пишет только импорт ``git log``, а
``task.completed_commit`` — закрытие задачи, и там бывает сокращённый sha. Одним
коммитом считаются sha, где один — начало другого; в пакет идёт более длинный.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final

from sqlalchemy import select

from cod_doc.infra.models import ADRModel, CommitLinkModel, TaskDocumentModel, TaskModel
from cod_doc.services import relation_service

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.context_types import (
        AdrRelationCard,
        CommitCard,
        RelatedEntry,
        RelatedSlot,
        StoryTaskDocCard,
    )

#: Столько последних коммитов идёт в пакет; сколько их всего — в ``StoryTrace.total``.
MAX_COMMITS: Final = 20
#: Короче этого sha — не сокращение, а что угодно: сравнивается только целиком.
_MIN_SHA_PREFIX: Final = 7
_COMMIT_TITLE_CHARS: Final = 80
_NO_DATE: Final = datetime.min.replace(tzinfo=UTC)


@dataclass(slots=True)
class StoryTrace:
    """Слоты L2 и общее число записей в слотах, урезанных потолком."""

    slots: dict[RelatedSlot, list[RelatedEntry]]
    total: dict[RelatedSlot, int] = field(default_factory=dict)


@dataclass(slots=True)
class _Commit:
    sha: str
    task_ids: set[str]
    ts: datetime | None
    title: str | None


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite отдаёт время без зоны, Postgres — с зоной."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _same_commit(full: str, other: str) -> bool:
    return full == other or (len(other) >= _MIN_SHA_PREFIX and full.startswith(other))


def _commits(session: Session, project_id: ProjectId, task_ids: Sequence[str]) -> list[CommitCard]:
    """Коммиты задач без повторов: свежие первыми, без даты — в конце."""
    linked = [
        _Commit(
            row.sha.lower(),
            {row.task_id},
            _as_utc(row.ts),
            (row.message or "").partition("\n")[0][:_COMMIT_TITLE_CHARS] or None,
        )
        for row in session.execute(
            select(
                CommitLinkModel.sha,
                CommitLinkModel.task_id,
                CommitLinkModel.ts,
                CommitLinkModel.message,
            )
            .where(CommitLinkModel.project_id == project_id, CommitLinkModel.task_id.in_(task_ids))
            .order_by(CommitLinkModel.row_id)
        )
    ]
    completed = [
        _Commit(sha, {row.task_id}, _as_utc(row.completed_at), None)
        for row in session.execute(
            select(TaskModel.completed_commit, TaskModel.task_id, TaskModel.completed_at)
            .where(TaskModel.project_id == project_id, TaskModel.task_id.in_(task_ids))
            .order_by(TaskModel.task_id)
        )
        if (sha := (row.completed_commit or "").strip().lower())
    ]
    # Длинные sha первыми, при равной длине — из git log: у него дата и заголовок коммита.
    merged: list[_Commit] = []
    for commit in sorted([*linked, *completed], key=lambda c: -len(c.sha)):
        known = next((m for m in merged if _same_commit(m.sha, commit.sha)), None)
        if known is None:
            merged.append(commit)
            continue
        known.task_ids |= commit.task_ids
        if known.title is None and commit.title is not None:
            known.title, known.ts = commit.title, commit.ts
        known.ts = known.ts or commit.ts
    merged.sort(key=lambda c: c.sha)
    merged.sort(key=lambda c: c.ts or _NO_DATE, reverse=True)
    cards: list[CommitCard] = []
    for commit in merged:
        owners = [t for t in task_ids if t in commit.task_ids]
        cards.append(
            {
                "sha": commit.sha,
                "title": commit.title,
                "why": f"commit:{owners[0]}",
                "task_ids": owners,
                "ts": commit.ts.isoformat() if commit.ts else None,
            }
        )
    return cards


def _adrs(
    session: Session, project_id: ProjectId, task_ids: Sequence[str]
) -> list[AdrRelationCard]:
    order = {task_id: i for i, task_id in enumerate(task_ids)}
    via: dict[str, str] = {}
    for task_id, adr_id in relation_service.task_adrs(
        session, project_id=project_id, task_ids=task_ids
    ):
        if adr_id not in via or order[task_id] < order[via[adr_id]]:
            via[adr_id] = task_id
    rows = session.execute(
        select(ADRModel.adr_id, ADRModel.title, ADRModel.status)
        .where(ADRModel.project_id == project_id, ADRModel.adr_id.in_(via))
        .order_by(ADRModel.adr_id)
    )
    return [
        {
            "ref": f"adr:{row.adr_id}",
            "title": row.title,
            "why": f"adr:via_task:{via[row.adr_id]}",
            "resolved": True,
            "adr_id": row.adr_id,
            "status": str(row.status),
        }
        for row in rows
    ]


def _task_documents(
    session: Session, project_id: ProjectId, task_ids: Sequence[str]
) -> list[StoryTaskDocCard]:
    rows = session.execute(
        select(TaskModel.task_id, TaskDocumentModel.key, TaskDocumentModel.title)
        .join(TaskModel, TaskModel.row_id == TaskDocumentModel.task_id)
        .where(TaskModel.project_id == project_id, TaskModel.task_id.in_(task_ids))
        .order_by(TaskDocumentModel.key)
    ).all()
    order = {task_id: i for i, task_id in enumerate(task_ids)}
    return [
        {
            "kind": "task_doc",
            "task_id": row.task_id,
            "key": row.key,
            "title": row.title,
            "why": f"doc:via_task:{row.task_id}",
        }
        for row in sorted(rows, key=lambda r: order[r.task_id])
    ]


def story_trace(
    session: Session,
    project_id: ProjectId,
    task_ids: Sequence[str],
    *,
    known_adrs: frozenset[str] = frozenset(),
) -> StoryTrace:
    """L2-материал истории по её задачам; ``known_adrs`` — ссылки ADR, что уже в пакете."""
    adrs = _adrs(session, project_id, task_ids)
    commits = _commits(session, project_id, task_ids)
    trace = StoryTrace(
        slots={
            "adrs": [a for a in adrs if a["ref"] not in known_adrs],
            "commits": [*commits[:MAX_COMMITS]],
            "documents": [*_task_documents(session, project_id, task_ids)],
        }
    )
    if len(commits) > MAX_COMMITS:
        trace.total["commits"] = len(commits)
    return trace
