"""ADR-002: AdrService — CRUD + supersede DAG + task linking.

Public entry points (consumed by MCP wrappers in ``cod_doc.mcp.tools.adr_tools``
and CLI in ``cod_doc.cli.adr``):

- ``create(...)`` — new ADR with auto-allocated id (next ADR-NNN).
- ``get(project_id, adr_id)`` — single ADR with diagrams + task links.
- ``list_for_project(project_id, status?)`` — filtered listing.
- ``update(adr_id, **changes)`` — status / title / context / decision /
  alternatives / consequences / decided_at.
- ``add_diagram(adr_id, title?, mermaid, position?)``.
- ``supersede(new_adr_id, old_adr_id, reason?)`` — create edge AND
  mark old as ``superseded`` in one transaction.
- ``link_task(adr_id, task_id, relation='implements')``.
- ``relate(from_adr_id, to_adr_id, kind)`` / ``unrelate(...)`` — связи
  «уточняет» (``amends``) и «опирается на» (``depends_on``), ARG-001.
- ``set_topic(adr_id, topic)`` — положить решение на полку (ARG-008).
- ``graph(project_id)`` — full supersede DAG + status-by-node payload.
- ``render_markdown(...)`` — project one ADR through the default Jinja
  template into a markdown string (for export / git-visibility).
- ``export_to_disk(...)`` — write all ADRs of a project to
  ``<project_root>/docs/adr/ADR-NNN.md`` (idempotent: same content =>
  same file, no spurious diffs).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal, TypedDict, overload

from jinja2 import Environment, FileSystemLoader, select_autoescape
from sqlalchemy import func, select

from cod_doc.domain.entities import (
    ADRRelationKind,
    ADRStatus,
    ADRTaskRelation,
    EntityKind,
)
from cod_doc.infra import ordering
from cod_doc.infra.models import (
    ADRDiagramModel,
    ADRModel,
    ADRRelationModel,
    ADRSupersedeModel,
    ADRTaskModel,
    DocumentModel,
    LinkModel,
    ProjectModel,
    SectionModel,
    TaskModel,
)
from cod_doc.infra.models.adrs import ADR_RELATION_KINDS
from cod_doc.services import activity_service, adr_topic_service, search_service
from cod_doc.services import revision_service as rev
from cod_doc.services.sync_service import leases

if TYPE_CHECKING:
    from sqlalchemy.orm import InstrumentedAttribute, Session

    from cod_doc.domain.ids import ProjectId


def _diff(op: str, **fields: object) -> str:
    return json.dumps({"op": op, **fields}, ensure_ascii=False)


class ADRNotFoundError(LookupError):
    pass


class ADRAlreadyExistsError(ValueError):
    pass


class ADRRelationExistsError(ValueError):
    """ARG-001: такая связь уже записана — повтор считается ошибкой вызывающего."""


class ADRRelationNotFoundError(LookupError):
    """ARG-001: снимаемой связи нет."""


class ADRImmutableError(ValueError):
    """Raised when ``update()`` is called on a non-mutable ADR.

    ADR mutability rules (vision §4):
    - PROPOSED — fully mutable.
    - ACCEPTED — only ``supersede()`` and ``deprecate()`` may change state;
      title / body fields are frozen. ``add_diagram`` is still allowed.
    - SUPERSEDED / DEPRECATED / REJECTED — terminal; nothing changes via
      ``update()``.
    """


# ----------------------------------------------------------------- #
# Helpers                                                            #
# ----------------------------------------------------------------- #


class AdrRelationPayload(TypedDict):
    """Другая сторона связи ADR→ADR."""

    adr_id: str
    title: str
    status: ADRStatus
    kind: ADRRelationKind
    reason: str | None


class AdrRelationsPayload(TypedDict):
    outgoing: list[AdrRelationPayload]
    incoming: list[AdrRelationPayload]


class AdrNodePayload(TypedDict):
    adr_id: str
    title: str
    status: ADRStatus


# Функциональная форма: ``from`` — ключевое слово.
AdrEdgePayload = TypedDict("AdrEdgePayload", {"from": str, "to": str, "reason": str | None})
AdrRelationEdgePayload = TypedDict(
    "AdrRelationEdgePayload",
    {"from": str, "to": str, "kind": ADRRelationKind, "reason": str | None},
)


class AdrGraphPayload(TypedDict):
    nodes: list[AdrNodePayload]
    edges: list[AdrEdgePayload]
    relations: list[AdrRelationEdgePayload]


class AdrDocRefPayload(TypedDict):
    doc_key: str
    title: str
    heading: str
    anchor: str


class AdrTaskRefPayload(TypedDict):
    task_id: str
    title: str
    status: str


class AdrBacklinksPayload(TypedDict):
    docs: list[AdrDocRefPayload]
    tasks: list[AdrTaskRefPayload]
    adrs: list[AdrNodePayload]


class AdrReferenceCounts(TypedDict):
    docs: int
    tasks: int


class AdrDiagramPayload(TypedDict):
    position: int
    title: str | None
    mermaid: str


class AdrTaskLinkPayload(TypedDict):
    task_id: str
    relation: ADRTaskRelation


class AdrFieldsPayload(TypedDict):
    """Поля самого решения."""

    adr_id: str
    title: str
    status: ADRStatus
    decided_at: str | None
    context: str | None
    decision: str | None
    alternatives: str | None
    consequences: str | None
    author: str
    topic: str | None
    created: str | None
    last_updated: str | None


class AdrDetailPayload(AdrFieldsPayload):
    """Решение с диаграммами и связями — ответ пишущих тулов ``adr_*``."""

    diagrams: list[AdrDiagramPayload]
    task_links: list[AdrTaskLinkPayload]
    relations: AdrRelationsPayload


class AdrCardPayload(AdrDetailPayload):
    """Карточка: плюс кто ссылается на решение."""

    referenced_by: AdrBacklinksPayload


_ADR_ID_RE = re.compile(r"^ADR-\d{3}$")
_LEGAL_STATUSES = {s.value for s in ADRStatus}
_LEGAL_RELATIONS = {r.value for r in ADRTaskRelation}


def _validate_adr_id(adr_id: str) -> None:
    if not _ADR_ID_RE.match(adr_id):
        raise ValueError(f"invalid adr_id {adr_id!r}; expected format 'ADR-NNN' (3 digits)")


_ADR_PREFIX = "ADR"


def _next_adr_id(session: Session, project_id: ProjectId, *, consume: bool = False) -> str:
    """Assign ``ADR-NNN`` as max-existing-N + 1, zero-padded to 3.

    CLO-030: с настроенным remote — номер из аренды (``consume=True``) или
    провизорный ``ADR-~xxxx`` с ``SYNC-107``; подсказка остаток не тратит.
    """
    if leases.enabled(session, project_id):
        if consume:
            return leases.lease_number(session, project_id, _ADR_PREFIX, kind="adr")
        hint = leases.peek_number(session, project_id, _ADR_PREFIX, kind="adr")
        if hint is not None:
            return hint
    rows = (
        session.execute(select(ADRModel.adr_id).where(ADRModel.project_id == project_id))
        .scalars()
        .all()
    )
    max_n = 0
    for aid in rows:
        m = _ADR_ID_RE.match(aid or "")
        if m:
            max_n = max(max_n, int(aid.split("-")[1]))
    return f"ADR-{max_n + 1:03d}"


def next_adr_id(session: Session, project_id: ProjectId) -> str:
    """Какой ``ADR-NNN`` получит следующий ``create`` без явного id (ADO-235).

    Только подсказка для формы: между показом и сохранением номер может
    занять другой автор — ``create`` всё равно выделяет его заново.
    """
    return _next_adr_id(session, project_id)


def _require(session: Session, project_id: ProjectId, adr_id: str) -> ADRModel:
    row = get(session, project_id, adr_id)
    if row is None:
        raise ADRNotFoundError(f"ADR not found: {adr_id} (project_id={project_id})")
    return row


# ----------------------------------------------------------------- #
# CRUD                                                                #
# ----------------------------------------------------------------- #


def create(
    session: Session,
    *,
    project_id: ProjectId,
    title: str,
    status: str = "proposed",
    decided_at: date | None = None,
    context: str | None = None,
    decision: str | None = None,
    alternatives: str | None = None,
    consequences: str | None = None,
    author: str = "human",
    adr_id: str | None = None,
) -> ADRModel:
    if status not in _LEGAL_STATUSES:
        raise ValueError(f"invalid status {status!r}; expected one of {sorted(_LEGAL_STATUSES)}")
    if adr_id is not None:
        _validate_adr_id(adr_id)
        existing = session.execute(
            select(ADRModel).where(
                ADRModel.project_id == project_id,
                ADRModel.adr_id == adr_id,
            )
        ).scalar_one_or_none()
        if existing is not None:
            raise ADRAlreadyExistsError(f"ADR {adr_id} already exists in project")
    else:
        adr_id = _next_adr_id(session, project_id, consume=True)

    now = datetime.now(UTC)
    row = ADRModel(
        project_id=project_id,
        adr_id=adr_id,
        title=title,
        status=ADRStatus(status),
        decided_at=decided_at,
        context=context,
        decision=decision,
        alternatives=alternatives,
        consequences=consequences,
        author=author,
        created=now,
        last_updated=now,
    )
    session.add(row)
    session.flush()
    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.ADR,
        entity_id=row.row_id,
        author=author,
        diff=_diff("create", adr_id=adr_id, status=status, title=title),
        reason="create",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "adr.created",
        author,
        scope_kind="adr",
        scope_id=adr_id,
        payload={"title": title, "status": status},
        summary=f"ADR {adr_id} created",
    )
    # CUR-012: keep the FTS index current without a manual reindex.
    search_service.index_adr(session, row)
    return row


def get(session: Session, project_id: ProjectId, adr_id: str) -> ADRModel | None:
    """ADR проекта; закреплённый провизорный ``ADR-~xxxx`` — по алиасу (CLO-030)."""

    def _by_id(value: str) -> ADRModel | None:
        return session.execute(
            select(ADRModel).where(ADRModel.project_id == project_id, ADRModel.adr_id == value)
        ).scalar_one_or_none()

    row = _by_id(adr_id)
    if row is None:
        current = leases.current_id(session, project_id, "adr", adr_id)
        if current is not None:
            row = _by_id(current)
    return row


def list_for_project(
    session: Session,
    project_id: ProjectId,
    *,
    status: str | None = None,
) -> list[ADRModel]:
    stmt = select(ADRModel).where(ADRModel.project_id == project_id)
    if status is not None:
        if status not in _LEGAL_STATUSES:
            raise ValueError(f"invalid status filter {status!r}")
        stmt = stmt.where(ADRModel.status == status)
    return list(session.execute(stmt.order_by(ADRModel.adr_id)).scalars())


_TERMINAL_STATUSES = {"superseded", "deprecated", "rejected"}


def update(
    session: Session,
    *,
    project_id: ProjectId,
    adr_id: str,
    title: str | None = None,
    status: str | None = None,
    decided_at: date | None = None,
    context: str | None = None,
    decision: str | None = None,
    alternatives: str | None = None,
    consequences: str | None = None,
    author: str = "human",
    reason: str | None = None,
) -> ADRModel:
    """Patch fields on an ADR. Mutability is gated by current status.

    - ``PROPOSED``: any field may change, including ``status`` (accept it
      via ``status="accepted"``, reject it via ``status="rejected"``).
    - ``ACCEPTED``: ``ADRImmutableError`` unless the caller is a no-op.
      Use :func:`supersede` to transition to ``SUPERSEDED``, or
      :func:`deprecate` to transition to ``DEPRECATED``.
    - Terminal (``SUPERSEDED``/``DEPRECATED``/``REJECTED``): any change
      raises ``ADRImmutableError``.
    """
    row = _require(session, project_id, adr_id)
    changed: dict[str, object] = {}
    new_status: ADRStatus | None = None
    # Tentatively collect every requested change (no-op fields are dropped).
    if status is not None and status != row.status:
        if status not in _LEGAL_STATUSES:
            raise ValueError(f"invalid status {status!r}")
        new_status = ADRStatus(status)
        changed["status"] = {"old": row.status, "new": status}
        # ARG-002 (RFC 34 F1): принятие без даты оставляло decided_at пустым —
        # так ADR-015 пролежал accepted без даты две недели. Дату ставит сервис,
        # а не форма: MCP и веб ведут себя одинаково. Явная дата побеждает,
        # уже записанная — тоже.
        if status == "accepted" and decided_at is None and row.decided_at is None:
            decided_at = datetime.now(UTC).date()
    if title is not None and title != row.title:
        changed["title"] = {"old": row.title, "new": title}
    if decided_at is not None and decided_at != row.decided_at:
        changed["decided_at"] = {
            "old": row.decided_at.isoformat() if row.decided_at else None,
            "new": decided_at.isoformat(),
        }
    if context is not None and context != row.context:
        changed["context"] = {"changed": True}
    if decision is not None and decision != row.decision:
        changed["decision"] = {"changed": True}
    if alternatives is not None and alternatives != row.alternatives:
        changed["alternatives"] = {"changed": True}
    if consequences is not None and consequences != row.consequences:
        changed["consequences"] = {"changed": True}

    if not changed:
        return row

    # Immutability gate: terminal states reject everything; ACCEPTED rejects
    # body/title/decided_at and any status change (use supersede/deprecate).
    if row.status in _TERMINAL_STATUSES:
        raise ADRImmutableError(
            f"ADR {adr_id} is in terminal status {str(row.status)!r}; cannot update"
        )
    if row.status == "accepted":
        body_fields = set(changed) - {"status"}
        # An ACCEPTED ADR may not change any body/title field via update().
        if body_fields:
            raise ADRImmutableError(
                f"ADR {adr_id} is ACCEPTED; body/title fields are frozen "
                f"(attempted to change: {sorted(body_fields)}). "
                f"Create a superseding ADR to amend the decision."
            )
        # Status changes from ACCEPTED must go through supersede()/deprecate(),
        # not through update().
        if "status" in changed:
            raise ADRImmutableError(
                f"ADR {adr_id} is ACCEPTED; use supersede() or deprecate() "
                f"to leave this state (attempted status change to "
                f"{str(status)!r})."
            )

    # All gates passed — apply changes.
    if new_status is not None:
        row.status = new_status
    if title is not None and "title" in changed:
        row.title = title
    if "decided_at" in changed:
        row.decided_at = decided_at
    if "context" in changed:
        row.context = context
    if "decision" in changed:
        row.decision = decision
    if "alternatives" in changed:
        row.alternatives = alternatives
    if "consequences" in changed:
        row.consequences = consequences
    row.last_updated = datetime.now(UTC)
    session.flush()
    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.ADR,
        entity_id=row.row_id,
        author=author,
        diff=_diff("update", adr_id=adr_id, **changed),
        reason=reason or "update",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "adr.updated",
        author,
        scope_kind="adr",
        scope_id=adr_id,
        payload={"changed": list(changed.keys())},
        summary=f"ADR {adr_id} updated",
    )
    search_service.index_adr(session, row)
    return row


_SYNCABLE_FIELDS = ("title", "decided_at", "context", "decision", "alternatives", "consequences")


def sync_body(
    session: Session,
    *,
    project_id: ProjectId,
    adr_id: str,
    title: str | None = None,
    decided_at: date | None = None,
    context: str | None = None,
    decision: str | None = None,
    alternatives: str | None = None,
    consequences: str | None = None,
    author: str = "human",
    reason: str | None = None,
    clear_decided_at: bool = False,
) -> ADRModel:
    """Re-sync an ADR's body from its markdown projection, ignoring the status gate.

    :func:`update` refuses body edits on ACCEPTED and on terminal statuses,
    and that refusal is right: an accepted decision is not amended in place,
    it is superseded. That rule protects the **decision**.

    This function serves the other direction. The DB row is a projection of a
    markdown file which some projects treat as the source of truth; when the
    file is corrected — a broken citation, a missing section, a heading the
    parser could not map — the row has to follow. The decision does not
    change; its record does. Blocking that leaves the registry knowingly
    stale, with no legal way to repair it (ADO-168).

    Two things keep the guarantee intact:

    - ``status`` is not a parameter. Moving between statuses stays a
      decision-level act and still goes through :func:`update` (from
      PROPOSED), :func:`deprecate` or :func:`supersede`.
    - The audit trail is distinguishable. The revision carries
      ``op=sync_body`` and the activity event is ``adr.body_synced``, so a
      projection sync never reads as a hand edit of a decision.

    A call that changes nothing is a no-op: no revision, no event.

    ``clear_decided_at`` (ARG-002) убирает дату решения: ``None`` в
    ``decided_at`` значит «не менять», поэтому очистке нужен свой флаг.
    Случай из жизни — ADR-009: черновик с датой, которая была датой
    предложения. Флаг вместе с ``decided_at`` противоречит сам себе и
    отвергается.
    """
    if clear_decided_at and decided_at is not None:
        raise ValueError("clear_decided_at and decided_at are mutually exclusive")
    row = _require(session, project_id, adr_id)

    incoming: dict[str, object] = {
        "title": title,
        "decided_at": decided_at,
        "context": context,
        "decision": decision,
        "alternatives": alternatives,
        "consequences": consequences,
    }
    changed: dict[str, object] = {}
    for field in _SYNCABLE_FIELDS:
        value = incoming[field]
        if value is None or value == getattr(row, field):
            continue
        if field == "decided_at":
            changed[field] = {
                "old": row.decided_at.isoformat() if row.decided_at else None,
                "new": decided_at.isoformat() if decided_at else None,
            }
        elif field == "title":
            changed[field] = {"old": row.title, "new": value}
        else:
            changed[field] = {"changed": True}
    if clear_decided_at and row.decided_at is not None:
        changed["decided_at"] = {"old": row.decided_at.isoformat(), "new": None}

    if not changed:
        return row

    for field in changed:
        setattr(row, field, incoming[field])
    row.last_updated = datetime.now(UTC)
    session.flush()

    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.ADR,
        entity_id=row.row_id,
        author=author,
        diff=_diff("sync_body", adr_id=adr_id, status=row.status, **changed),
        reason=reason or "sync_body",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "adr.body_synced",
        author,
        scope_kind="adr",
        scope_id=adr_id,
        payload={"changed": list(changed.keys()), "status": row.status},
        summary=f"ADR {adr_id} body synced from projection",
    )
    search_service.index_adr(session, row)
    return row


def deprecate(
    session: Session,
    *,
    project_id: ProjectId,
    adr_id: str,
    reason: str | None = None,
    author: str = "human",
) -> ADRModel:
    """Transition ``ACCEPTED`` (or ``PROPOSED``) → ``DEPRECATED``.

    The only legitimate way to retire an ADR without replacing it.
    Re-applying to an already-DEPRECATED ADR is idempotent (no-op).
    Terminal statuses other than DEPRECATED raise ``ADRImmutableError``.
    """
    row = _require(session, project_id, adr_id)
    if row.status == "deprecated":
        return row
    if row.status in _TERMINAL_STATUSES:
        raise ADRImmutableError(
            f"ADR {adr_id} is in terminal status {str(row.status)!r}; cannot deprecate"
        )
    old_status = row.status
    row.status = ADRStatus.DEPRECATED
    row.last_updated = datetime.now(UTC)
    session.flush()
    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.ADR,
        entity_id=row.row_id,
        author=author,
        diff=_diff("deprecate", adr_id=adr_id, old=old_status, reason=reason),
        reason=reason or "deprecate",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "adr.deprecated",
        author,
        scope_kind="adr",
        scope_id=adr_id,
        payload={"old_status": old_status, "reason": reason},
        summary=f"ADR {adr_id} deprecated",
    )
    search_service.index_adr(session, row)
    return row


def add_diagram(
    session: Session,
    *,
    project_id: ProjectId,
    adr_id: str,
    mermaid: str,
    title: str | None = None,
    position: int | None = None,
    author: str = "human",
) -> ADRDiagramModel:
    adr = _require(session, project_id, adr_id)
    if adr.status in _TERMINAL_STATUSES:
        raise ADRImmutableError(
            f"ADR {adr_id} is in terminal status {str(adr.status)!r}; "
            f"diagrams can only be added to PROPOSED or ACCEPTED ADRs"
        )
    if position is None:
        # Append at end.
        max_pos = session.execute(
            select(func.coalesce(func.max(ADRDiagramModel.position), -1)).where(
                ADRDiagramModel.adr_id == adr.row_id
            )
        ).scalar_one()
        position = int(max_pos) + 1
    row = ADRDiagramModel(
        adr_id=adr.row_id,
        position=position,
        title=title,
        mermaid=mermaid,
        # CLO-004: ранг между соседями по заявленной позиции; position диаграммы
        # — её номер в выдаче adr_get, он не пересчитывается.
        rank=ordering.insert_rank(session, ADRDiagramModel, position=position, adr_id=adr.row_id),
    )
    session.add(row)
    session.flush()
    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.ADR,
        entity_id=adr.row_id,
        author=author,
        diff=_diff(
            "add_diagram",
            adr_id=adr_id,
            position=position,
            title=title,
            diagram_id=row.row_id,
        ),
        reason="add_diagram",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "adr.diagram_added",
        author,
        scope_kind="adr",
        scope_id=adr_id,
        payload={"position": position, "title": title, "diagram_id": row.row_id},
        summary=f"ADR {adr_id}: diagram added",
    )
    return row


def supersede(
    session: Session,
    *,
    project_id: ProjectId,
    superseding_adr_id: str,
    superseded_adr_id: str,
    reason: str | None = None,
    author: str = "human",
) -> ADRSupersedeModel:
    """Mark ``superseded_adr_id`` as superseded BY ``superseding_adr_id``.

    Two effects in one transaction:
    1. New row in ``adr_supersedes`` table (the DAG edge).
    2. Old ADR's status flipped to ``superseded`` (idempotent).

    Cycle detection: rejects an edge that would close a cycle in the
    supersede DAG (e.g. ``A → B`` exists, refuse ``B → A``).
    """
    if superseding_adr_id == superseded_adr_id:
        raise ValueError("an ADR cannot supersede itself")
    new = _require(session, project_id, superseding_adr_id)
    old = _require(session, project_id, superseded_adr_id)
    # Cycle check: walk supersedes from `old` (downstream); if we reach `new`,
    # the new edge would close a cycle.
    if _has_path(session, start_id=old.row_id, target_id=new.row_id):
        raise ValueError(
            f"supersede {superseding_adr_id} → {superseded_adr_id} "
            f"would create a cycle in the supersede DAG"
        )
    # Idempotency: don't create duplicate edge.
    existing = session.execute(
        select(ADRSupersedeModel).where(
            ADRSupersedeModel.superseding_id == new.row_id,
            ADRSupersedeModel.superseded_id == old.row_id,
        )
    ).scalar_one_or_none()
    is_new_edge = existing is None
    if existing is None:
        edge = ADRSupersedeModel(
            superseding_id=new.row_id,
            superseded_id=old.row_id,
            reason=reason,
            at=datetime.now(UTC),
        )
        session.add(edge)
    else:
        edge = existing
        if reason and not edge.reason:
            edge.reason = reason
    # Flip old status.
    flipped = False
    if old.status != "superseded":
        old.status = ADRStatus.SUPERSEDED
        old.last_updated = datetime.now(UTC)
        flipped = True
    session.flush()
    if is_new_edge:
        # Write a revision against the OLD ADR (the affected one).
        rev.write(
            session,
            project_id=project_id,
            entity_kind=EntityKind.ADR,
            entity_id=old.row_id,
            author=author,
            diff=_diff(
                "supersede",
                old=superseded_adr_id,
                new=superseding_adr_id,
                reason=reason,
                status_flipped=flipped,
            ),
            reason=reason or "supersede",
        )
        activity_service.emit_for_write(
            session,
            project_id,
            "adr.superseded",
            author,
            scope_kind="adr",
            scope_id=superseded_adr_id,
            payload={
                "superseded_by": superseding_adr_id,
                "reason": reason,
                "status_flipped": flipped,
            },
            summary=f"ADR {superseded_adr_id} superseded by {superseding_adr_id}",
        )
        search_service.index_adr(session, old)
    return edge


def _has_path(session: Session, *, start_id: int, target_id: int) -> bool:
    """DFS over `adr_supersedes` from ``start_id``; True iff ``target_id`` is reachable."""
    if start_id == target_id:
        return True
    seen: set[int] = set()
    stack: list[int] = [start_id]
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        if node == target_id:
            return True
        next_ids = (
            session.execute(
                select(ADRSupersedeModel.superseded_id).where(
                    ADRSupersedeModel.superseding_id == node
                )
            )
            .scalars()
            .all()
        )
        for nid in next_ids:
            if nid not in seen:
                stack.append(nid)
    return False


def set_topic(
    session: Session,
    *,
    project_id: ProjectId,
    adr_id: str,
    topic: str | None,
    author: str = "human",
    reason: str | None = None,
) -> ADRModel:
    """ARG-008: положить решение на полку; ``topic=None`` — снять в «Без темы».

    Работает в любом статусе, включая accepted и терминальные: полка — место,
    где решение лежит, а не его содержание, и заморозка тела её не касается
    (RFC 34 §3.4). Полка должна существовать — завести её здесь нельзя, это
    решение человека (``adr_topic_service.create``). Без изменений — no-op.
    """
    row = _require(session, project_id, adr_id)
    new = adr_topic_service.require(session, project_id, topic) if topic is not None else None
    new_id = new.row_id if new is not None else None
    if row.topic_id == new_id:
        return row
    old_name = adr_topic_service.name_by_id(session, project_id, row.topic_id)
    row.topic_id = new_id
    row.last_updated = datetime.now(UTC)
    session.flush()
    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.ADR,
        entity_id=row.row_id,
        author=author,
        diff=_diff("set_topic", adr_id=adr_id, old=old_name, new=topic),
        reason=reason or "set_topic",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "adr.topic_set",
        author,
        scope_kind="adr",
        scope_id=adr_id,
        payload={"old": old_name, "new": topic},
        summary=f"ADR {adr_id} → {topic or 'no topic'}",
    )
    return row


def topic_name(session: Session, adr: ADRModel) -> str | None:
    return adr_topic_service.name_by_id(session, adr.project_id, adr.topic_id)


def link_task(
    session: Session,
    *,
    project_id: ProjectId,
    adr_id: str,
    task_id: str,
    relation: str = "implements",
    author: str = "human",
) -> ADRTaskModel:
    if relation not in _LEGAL_RELATIONS:
        raise ValueError(
            f"invalid relation {relation!r}; expected one of {sorted(_LEGAL_RELATIONS)}"
        )
    adr = _require(session, project_id, adr_id)
    # Idempotency.
    existing = session.execute(
        select(ADRTaskModel).where(
            ADRTaskModel.adr_row_id == adr.row_id,
            ADRTaskModel.task_id == task_id,
            ADRTaskModel.relation == relation,
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    row = ADRTaskModel(adr_row_id=adr.row_id, task_id=task_id, relation=ADRTaskRelation(relation))
    session.add(row)
    session.flush()
    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.ADR,
        entity_id=adr.row_id,
        author=author,
        diff=_diff("link_task", adr_id=adr_id, task_id=task_id, relation=relation),
        reason="link_task",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "adr.task_linked",
        author,
        scope_kind="adr",
        scope_id=adr_id,
        payload={"task_id": task_id, "relation": relation},
        summary=f"ADR {adr_id} linked to task {task_id}",
    )
    return row


# ----------------------------------------------------------------- #
# Связи «уточняет» / «опирается на» (ARG-001, RFC 34 §3.1)           #
# ----------------------------------------------------------------- #


def _validate_relation_kind(kind: str) -> None:
    if kind not in ADR_RELATION_KINDS:
        raise ValueError(
            f"invalid relation kind {kind!r}; expected one of {list(ADR_RELATION_KINDS)}"
        )


def _has_relation_path(session: Session, *, start_id: int, target_id: int, kind: str) -> bool:
    """DFS по рёбрам одного вида; True, если из ``start_id`` достижим ``target_id``."""
    seen: set[int] = set()
    stack: list[int] = [start_id]
    while stack:
        node = stack.pop()
        if node == target_id:
            return True
        if node in seen:
            continue
        seen.add(node)
        stack.extend(
            session.execute(
                select(ADRRelationModel.to_id).where(
                    ADRRelationModel.from_id == node, ADRRelationModel.kind == kind
                )
            )
            .scalars()
            .all()
        )
    return False


def relate(
    session: Session,
    *,
    project_id: ProjectId,
    from_adr_id: str,
    to_adr_id: str,
    kind: str,
    reason: str | None = None,
    author: str = "human",
) -> ADRRelationModel:
    """Записать, что ``from_adr_id`` уточняет (``amends``) или опирается на
    (``depends_on``) ``to_adr_id``.

    Статусы обоих решений не меняются — в этом отличие от :func:`supersede`.
    Связь заводится в любом статусе источника: это запись об отношении, а не
    правка решения, поэтому заморозка accepted её не касается. Черновик
    ADR-016 может заявить, что уточнит ADR-010, ещё до принятия.

    Повтор той же связи — :class:`ADRRelationExistsError`: вызывающий
    считает, что связи нет, и молча согласиться значило бы потерять его
    ``reason``. Цикл внутри одного вида отвергается: два решения не могут
    уточнять друг друга, и порядок принятия по ``depends_on`` должен
    существовать.

    Ревизия пишется на ``from``-решение: связь — его утверждение.
    """
    _validate_relation_kind(kind)
    if from_adr_id == to_adr_id:
        raise ValueError("an ADR cannot relate to itself")
    src = _require(session, project_id, from_adr_id)
    dst = _require(session, project_id, to_adr_id)
    existing = session.execute(
        select(ADRRelationModel).where(
            ADRRelationModel.from_id == src.row_id,
            ADRRelationModel.to_id == dst.row_id,
            ADRRelationModel.kind == kind,
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ADRRelationExistsError(
            f"{from_adr_id} already {kind} {to_adr_id}; "
            f"remove it with unrelate first to change the reason"
        )
    if _has_relation_path(session, start_id=dst.row_id, target_id=src.row_id, kind=kind):
        raise ValueError(f"{kind} {from_adr_id} → {to_adr_id} would create a cycle")
    edge = ADRRelationModel(
        from_id=src.row_id,
        to_id=dst.row_id,
        kind=ADRRelationKind(kind),
        reason=reason,
        at=datetime.now(UTC),
    )
    session.add(edge)
    session.flush()
    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.ADR,
        entity_id=src.row_id,
        author=author,
        diff=_diff("relate", adr_id=from_adr_id, to=to_adr_id, kind=kind, reason=reason),
        reason=reason or "relate",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "adr.related",
        author,
        scope_kind="adr",
        scope_id=from_adr_id,
        payload={"to": to_adr_id, "kind": kind, "reason": reason},
        summary=f"ADR {from_adr_id} {kind} {to_adr_id}",
    )
    return edge


def unrelate(
    session: Session,
    *,
    project_id: ProjectId,
    from_adr_id: str,
    to_adr_id: str,
    kind: str,
    reason: str | None = None,
    author: str = "human",
) -> None:
    """Снять связь, записанную :func:`relate`. Нет связи — :class:`ADRRelationNotFoundError`."""
    _validate_relation_kind(kind)
    src = _require(session, project_id, from_adr_id)
    dst = _require(session, project_id, to_adr_id)
    edge = session.execute(
        select(ADRRelationModel).where(
            ADRRelationModel.from_id == src.row_id,
            ADRRelationModel.to_id == dst.row_id,
            ADRRelationModel.kind == kind,
        )
    ).scalar_one_or_none()
    if edge is None:
        raise ADRRelationNotFoundError(f"no {kind} relation {from_adr_id} → {to_adr_id}")
    old_reason = edge.reason
    session.delete(edge)
    session.flush()
    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.ADR,
        entity_id=src.row_id,
        author=author,
        diff=_diff("unrelate", adr_id=from_adr_id, to=to_adr_id, kind=kind, old_reason=old_reason),
        reason=reason or "unrelate",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "adr.unrelated",
        author,
        scope_kind="adr",
        scope_id=from_adr_id,
        payload={"to": to_adr_id, "kind": kind, "reason": reason},
        summary=f"ADR {from_adr_id} no longer {kind} {to_adr_id}",
    )


def relations(session: Session, adr: ADRModel) -> AdrRelationsPayload:
    """Связи ADR в обе стороны: ``outgoing`` — что он заявляет, ``incoming`` — кто о нём.

    Каждая запись несёт заголовок и статус другой стороны: карточке и
    агенту нужно «уточнит ADR-010 (accepted)», а не голый номер.
    """
    other = ADRModel.__table__.alias("other_adr")

    def _side(
        own_col: InstrumentedAttribute[int], other_col: InstrumentedAttribute[int]
    ) -> list[AdrRelationPayload]:
        rows = session.execute(
            select(
                other.c.adr_id,
                other.c.title,
                other.c.status,
                ADRRelationModel.kind,
                ADRRelationModel.reason,
            )
            .select_from(ADRRelationModel)
            .join(other, other.c.row_id == other_col)
            .where(own_col == adr.row_id)
            .order_by(ADRRelationModel.kind, other.c.adr_id)
        ).all()
        return [
            {
                "adr_id": r.adr_id,
                "title": r.title,
                "status": r.status,
                "kind": r.kind,
                "reason": r.reason,
            }
            for r in rows
        ]

    return {
        "outgoing": _side(ADRRelationModel.from_id, ADRRelationModel.to_id),
        "incoming": _side(ADRRelationModel.to_id, ADRRelationModel.from_id),
    }


def graph(session: Session, project_id: ProjectId) -> AdrGraphPayload:
    """Return the supersede DAG for ``project_id``:

    {
      "nodes": [{adr_id, title, status}, ...],
      "edges": [{from: adr_id, to: adr_id, reason}, ...]
    }
    """
    nodes = list(
        session.execute(
            select(ADRModel.adr_id, ADRModel.title, ADRModel.status)
            .where(ADRModel.project_id == project_id)
            .order_by(ADRModel.adr_id)
        ).all()
    )
    # Join edges to adr_id strings.
    new_alias = ADRModel.__table__.alias("new_adr")
    old_alias = ADRModel.__table__.alias("old_adr")
    edge_rows = session.execute(
        select(
            new_alias.c.adr_id.label("new_id"),
            old_alias.c.adr_id.label("old_id"),
            ADRSupersedeModel.reason,
        )
        .select_from(ADRSupersedeModel)
        .join(new_alias, new_alias.c.row_id == ADRSupersedeModel.superseding_id)
        .join(old_alias, old_alias.c.row_id == ADRSupersedeModel.superseded_id)
        .where(new_alias.c.project_id == project_id)
    ).all()
    from_alias = ADRModel.__table__.alias("rel_from")
    to_alias = ADRModel.__table__.alias("rel_to")
    rel_rows = session.execute(
        select(
            from_alias.c.adr_id.label("from_id"),
            to_alias.c.adr_id.label("to_id"),
            ADRRelationModel.kind,
            ADRRelationModel.reason,
        )
        .select_from(ADRRelationModel)
        .join(from_alias, from_alias.c.row_id == ADRRelationModel.from_id)
        .join(to_alias, to_alias.c.row_id == ADRRelationModel.to_id)
        .where(from_alias.c.project_id == project_id)
        .order_by(from_alias.c.adr_id, ADRRelationModel.kind)
    ).all()
    return {
        "nodes": [{"adr_id": n.adr_id, "title": n.title, "status": n.status} for n in nodes],
        "edges": [{"from": e.new_id, "to": e.old_id, "reason": e.reason} for e in edge_rows],
        # ARG-001: связи без смены статуса — отдельным списком, чтобы
        # потребители ``edges`` (страница графа, CLI) читали только замены.
        "relations": [
            {"from": r.from_id, "to": r.to_id, "kind": r.kind, "reason": r.reason} for r in rel_rows
        ],
    }


# ----------------------------------------------------------------- #
# Helpers for MCP dict-ification                                     #
# ----------------------------------------------------------------- #


def backlinks(session: Session, project_id: ProjectId, adr_id: str) -> AdrBacklinksPayload:
    """ADO-230: кто ссылается на ``adr_id`` — секции документов, задачи, ADR.

    Документы — по таблице ``link``: парсер ссылок уже ловит голое
    ``ADR-NNN`` в секциях и пишет ``to_adr_id``. Задачи и тела ADR в ``link``
    не попадают, их сканируем ``LIKE`` и отсеиваем по границе слова: FTS тут
    не годится — префиксный матч на ``ADR-012`` ловит и ``ADR-0120``, а сам
    индекс best-effort. Связи ``adr_task`` и рёбра supersede сюда не входят:
    у них свои блоки на карточке.
    """
    word = re.compile(rf"(?<![\w-]){re.escape(adr_id)}(?![\w-])")
    pattern = f"%{adr_id}%"

    doc_rows = session.execute(
        select(
            DocumentModel.doc_key, DocumentModel.title, SectionModel.heading, SectionModel.anchor
        )
        .select_from(LinkModel)
        .join(SectionModel, SectionModel.row_id == LinkModel.from_section_id)
        .join(DocumentModel, DocumentModel.row_id == SectionModel.document_id)
        .where(LinkModel.project_id == project_id, LinkModel.to_adr_id == adr_id)
        .order_by(DocumentModel.doc_key, *ordering.order_by(SectionModel))
    ).all()
    docs: list[AdrDocRefPayload] = []
    seen: set[tuple[str, str]] = set()
    for r in doc_rows:
        if (r.doc_key, r.anchor) in seen:
            continue
        seen.add((r.doc_key, r.anchor))
        docs.append(
            {"doc_key": r.doc_key, "title": r.title, "heading": r.heading, "anchor": r.anchor}
        )

    task_rows = session.execute(
        select(
            TaskModel.task_id,
            TaskModel.title,
            TaskModel.status,
            TaskModel.description,
            TaskModel.acceptance,
        )
        .where(
            TaskModel.project_id == project_id,
            TaskModel.description.like(pattern) | TaskModel.acceptance.like(pattern),
        )
        .order_by(TaskModel.task_id)
    ).all()
    tasks: list[AdrTaskRefPayload] = [
        {"task_id": r.task_id, "title": r.title, "status": r.status}
        for r in task_rows
        if word.search(r.description or "") or word.search(r.acceptance or "")
    ]

    body_cols = (ADRModel.context, ADRModel.decision, ADRModel.alternatives, ADRModel.consequences)
    adr_rows = session.execute(
        select(ADRModel.adr_id, ADRModel.title, ADRModel.status, *body_cols)
        .where(
            ADRModel.project_id == project_id,
            ADRModel.adr_id != adr_id,
            body_cols[0].like(pattern)
            | body_cols[1].like(pattern)
            | body_cols[2].like(pattern)
            | body_cols[3].like(pattern),
        )
        .order_by(ADRModel.adr_id)
    ).all()
    adrs: list[AdrNodePayload] = [
        {"adr_id": r.adr_id, "title": r.title, "status": r.status}
        for r in adr_rows
        if any(word.search(text or "") for text in (r[3], r[4], r[5], r[6]))
    ]
    return {"docs": docs, "tasks": tasks, "adrs": adrs}


def reference_counts(session: Session, project_id: ProjectId) -> dict[str, AdrReferenceCounts]:
    """ARG-004: сколько секций документов и задач ссылается на каждый ADR.

    Для строки фактов в списке: «на него ссылаются 6 секций, задач нет».
    Секции считаются по таблице ``link`` (как в :func:`backlinks`), задачи —
    только явные связи ``adr_task``: упоминание в тексте задачи — не опора.
    Два агрегирующих запроса на весь проект, а не :func:`backlinks` на
    каждую строку со сканом текста.
    """
    out: dict[str, AdrReferenceCounts] = {}
    for adr_id, n in session.execute(
        select(LinkModel.to_adr_id, func.count(func.distinct(LinkModel.from_section_id)))
        .where(LinkModel.project_id == project_id, LinkModel.to_adr_id.is_not(None))
        .group_by(LinkModel.to_adr_id)
    ).all():
        if adr_id is not None:  # отфильтровано в WHERE; проверка — для типов
            out.setdefault(adr_id, {"docs": 0, "tasks": 0})["docs"] = int(n)
    for adr_id, n in session.execute(
        select(ADRModel.adr_id, func.count(func.distinct(ADRTaskModel.task_id)))
        .join(ADRTaskModel, ADRTaskModel.adr_row_id == ADRModel.row_id)
        .where(ADRModel.project_id == project_id)
        .group_by(ADRModel.adr_id)
    ).all():
        out.setdefault(adr_id, {"docs": 0, "tasks": 0})["tasks"] = int(n)
    return out


def _fields(session: Session, adr: ADRModel) -> AdrFieldsPayload:
    return {
        "adr_id": adr.adr_id,
        "title": adr.title,
        "status": adr.status,
        "decided_at": adr.decided_at.isoformat() if adr.decided_at else None,
        "context": adr.context,
        "decision": adr.decision,
        "alternatives": adr.alternatives,
        "consequences": adr.consequences,
        "author": adr.author,
        "topic": topic_name(session, adr),
        "created": adr.created.isoformat() if adr.created else None,
        "last_updated": adr.last_updated.isoformat() if adr.last_updated else None,
    }


def _diagrams(session: Session, adr: ADRModel) -> list[AdrDiagramPayload]:
    diagrams = (
        session.execute(
            select(ADRDiagramModel)
            .where(ADRDiagramModel.adr_id == adr.row_id)
            .order_by(*ordering.order_by(ADRDiagramModel))
        )
        .scalars()
        .all()
    )
    return [{"position": d.position, "title": d.title, "mermaid": d.mermaid} for d in diagrams]


def _task_links(session: Session, adr: ADRModel) -> list[AdrTaskLinkPayload]:
    links = (
        session.execute(select(ADRTaskModel).where(ADRTaskModel.adr_row_id == adr.row_id))
        .scalars()
        .all()
    )
    return [{"task_id": link.task_id, "relation": link.relation} for link in links]


@overload
def adr_to_dict(
    session: Session, adr: ADRModel, *, include_backlinks: Literal[False] = False
) -> AdrDetailPayload: ...
@overload
def adr_to_dict(
    session: Session, adr: ADRModel, *, include_backlinks: Literal[True]
) -> AdrCardPayload: ...
def adr_to_dict(
    session: Session, adr: ADRModel, *, include_backlinks: bool = False
) -> AdrDetailPayload | AdrCardPayload:
    detail: AdrDetailPayload = {
        **_fields(session, adr),
        "diagrams": _diagrams(session, adr),
        "task_links": _task_links(session, adr),
        "relations": relations(session, adr),
    }
    if not include_backlinks:
        return detail
    # Три запроса со сканом текста — только по явной просьбе (карточка,
    # adr_get, adr show), а не в каждом списочном вызове.
    return {**detail, "referenced_by": backlinks(session, adr.project_id, adr.adr_id)}


# ----------------------------------------------------------------- #
# Markdown projection (P2-1)                                          #
# ----------------------------------------------------------------- #


_STATUS_ICON = {
    "proposed": "✏️",
    "accepted": "✅",
    "superseded": "🔁",
    "deprecated": "⚠️",
    "rejected": "❌",
}

# Locate the bundled default template relative to the package root.
_PKG_ROOT = Path(__file__).resolve().parents[2]
_TEMPLATES_DIR = _PKG_ROOT / "templates"
_jinja_env = Environment(
    loader=FileSystemLoader(str(_TEMPLATES_DIR)),
    autoescape=select_autoescape(disabled_extensions=("j2",), default=False),
    keep_trailing_newline=True,
    trim_blocks=False,
    lstrip_blocks=False,
)


def render_markdown(
    session: Session,
    *,
    project_id: ProjectId,
    adr_id: str,
    template: str = "adr_default.md.j2",
) -> str:
    """Render one ADR through the Jinja template into markdown.

    Pure function: no I/O beyond reading the template. The DB session
    is used only to fetch the ADR + diagrams + task-links.
    """
    row = _require(session, project_id, adr_id)
    context: dict[str, object] = {**adr_to_dict(session, row)}
    context["status_icon"] = _STATUS_ICON.get(row.status, "•")
    # Resolve the supersedes chain: list of ADR-NNN ids that THIS one replaces.
    superseded_rows = session.execute(
        select(ADRSupersedeModel, ADRModel.adr_id)
        .join(ADRModel, ADRModel.row_id == ADRSupersedeModel.superseded_id)
        .where(ADRSupersedeModel.superseding_id == row.row_id)
    ).all()
    context["supersedes"] = [
        {"adr_id": adr_id_str, "reason": edge.reason} for edge, adr_id_str in superseded_rows
    ]
    context["adr_id"] = row.adr_id
    tmpl = _jinja_env.get_template(template)
    return tmpl.render(**context)


def export_to_disk(
    session: Session,
    *,
    project_id: ProjectId,
    out_dir: Path | str | None = None,
) -> list[Path]:
    """Project every ADR of ``project_id`` into ``<out_dir>/ADR-NNN.md``.

    ``out_dir`` defaults to ``<project.root_path>/docs/adr``. Idempotent:
    files whose content matches the new rendering are skipped, so re-running
    produces no spurious diffs. Returns the list of paths that were written
    (new or changed). Caller is responsible for any commit / cleanup.
    """
    proj = session.execute(
        select(ProjectModel).where(ProjectModel.row_id == project_id)
    ).scalar_one_or_none()
    if proj is None:
        raise LookupError(f"project not found: id={project_id}")
    if out_dir is None:
        out_dir = Path(proj.root_path) / "docs" / "adr"
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    for adr in list_for_project(session, project_id):
        rendered = render_markdown(
            session,
            project_id=project_id,
            adr_id=adr.adr_id,
        )
        target = out_path / f"{adr.adr_id}.md"
        if target.exists() and target.read_text(encoding="utf-8") == rendered:
            continue
        target.write_text(rendered, encoding="utf-8")
        written.append(target)
    return written
