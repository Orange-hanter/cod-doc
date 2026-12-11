"""PER-008 (RFC 42 §3.7): истории без исполнителя и правила системы без адресата.

Две находки, не больше одной на историю:

- **история без исполнителя** — ни одного ребра ``acted_by``: роль осталась
  свободным текстом (``story_create`` с нерезолвленным ``persona``) или
  история пришла мимо справочника;
- **правило без адресата** — среди исполнителей роль ``kind=system``, а
  ``concerns`` пуст. ``set_personas`` такой набор не пишет, но он возникает,
  когда роль переводят в ``system`` или рёбра приходят синком.

Считаются все истории проекта, включая ``deferred``: статус истории говорит о
работе, а не о том, чья она. Удалённой истории нет в ``user_story`` — её находка
закрывается сверкой. Отпечаток — uid истории и вид находки, поэтому смена
``story_id`` находку не сиротит.

``close_after_misses=1``: правила детерминированы, промахов не бывает.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.domain.entities import PersonaKind
from cod_doc.domain.relation_types import PERSONA_EDGE_TYPES
from cod_doc.infra.models import PersonaModel, RelationModel, UserStoryModel
from cod_doc.services import activity_service, finding_service, story_service
from cod_doc.services.activity_service import _uuid7
from cod_doc.services.finding_service import FindingSeed

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

FINDING_SOURCE = "routine"
FINDING_SOURCE_REF = "story_persona_missing"
CLOSE_AFTER_MISSES = 1
DEFAULT_AUTHOR = "routine:story_persona_missing"

NO_ACTOR = "story_no_actor"
RULE_NO_ADDRESSEE = "story_rule_no_addressee"


@dataclass(frozen=True)
class PersonaIssue:
    """``code`` и ``scope_id`` (uid истории) идут в отпечаток — это контракт."""

    code: str
    scope_id: str
    story_id: str
    title: str
    body: str
    severity: str = "minor"
    scope_kind: str = "story"


def catalog_exists(session: Session, project_id: int) -> bool:
    """Заведён ли справочник ролей. Без него любой вердикт бессмыслен."""
    return (
        session.execute(
            select(PersonaModel.row_id).where(PersonaModel.project_id == project_id).limit(1)
        ).first()
        is not None
    )


def assess(session: Session, project_id: int, *, project_slug: str) -> list[PersonaIssue]:
    actors: dict[str, list[PersonaModel]] = {}
    addressed: set[str] = set()
    for type_name, from_uid, persona in session.execute(
        select(RelationModel.type, RelationModel.from_uid, PersonaModel)
        .join(PersonaModel, PersonaModel.uid == RelationModel.to_uid)
        .where(
            RelationModel.project_id == project_id,
            RelationModel.type.in_(PERSONA_EDGE_TYPES),
        )
    ):
        if type_name == "acted_by":
            actors.setdefault(from_uid, []).append(persona)
        else:
            addressed.add(from_uid)

    stories = session.scalars(
        select(UserStoryModel)
        .where(UserStoryModel.project_id == project_id)
        .order_by(UserStoryModel.story_id)
    ).all()
    labels = story_service.role_labels(session, project_id=project_id, stories=stories)
    issues: list[PersonaIssue] = []
    for story in stories:
        sid, uid = story.story_id, story.uid or story.story_id
        acting = actors.get(uid, [])
        cmd = f"cod-doc story personas {sid} -p {project_slug}"
        if not acting:
            issues.append(
                PersonaIssue(
                    code=NO_ACTOR,
                    scope_id=uid,
                    story_id=sid,
                    title=f"{sid}: история без исполнителя",
                    body=(
                        f"У истории нет ребра acted_by (роль в тексте: «{labels[sid]['persona']}»). "
                        f"Назначь исполнителя: {cmd} --acted-by <роль> "
                        "(MCP: story_set_personas; справочник — persona_list)."
                    ),
                )
            )
        elif uid not in addressed and any(p.kind == PersonaKind.SYSTEM.value for p in acting):
            acted = " ".join(f"--acted-by {p.key}" for p in acting)
            issues.append(
                PersonaIssue(
                    code=RULE_NO_ADDRESSEE,
                    scope_id=uid,
                    story_id=sid,
                    title=f"{sid}: правило без адресата",
                    body=(
                        "Исполнитель — система, а concerns пуст: не видно, в чьих интересах "
                        f"правило. Укажи адресата: {cmd} {acted} --concerns <роль> "
                        "(MCP: story_set_personas)."
                    ),
                )
            )
    return issues


def _seed_for(issue: PersonaIssue) -> FindingSeed:
    fingerprint, _basis = finding_service.fingerprint_routine(
        source=FINDING_SOURCE,
        check_name=issue.code,
        scope_kind=issue.scope_kind,
        scope_id=issue.scope_id,
    )
    return FindingSeed(
        fingerprint=fingerprint,
        source=FINDING_SOURCE,
        source_ref=FINDING_SOURCE_REF,
        kind=issue.code,
        title=issue.title,
        body=issue.body,
        severity=issue.severity,
        payload={
            "scope_kind": issue.scope_kind,
            "scope_id": issue.scope_id,
            "story_id": issue.story_id,
        },
    )


def sync(
    session: Session,
    *,
    project_id: int,
    project_slug: str,
    author: str = DEFAULT_AUTHOR,
) -> dict[str, int | bool]:
    """Посчитать находки и свести их с партицией ``story_persona_missing``.

    Справочника ролей нет — ничего не пишем и **не сверяем**: «без исполнителя»
    тогда каждая история, а пустой набор отпечатков закрыл бы открытые находки
    как «вылеченные», хотя их просто не рассматривали (то же правило, что у
    ``doc_node_health`` без дерева).
    """
    if not catalog_exists(session, project_id):
        return {"catalog": False, "issues": 0}

    issues = assess(session, project_id, project_slug=project_slug)
    seeds = [_seed_for(issue) for issue in issues]
    ingested = finding_service.ingest_findings(
        session,
        project_id=project_id,
        source_run_id=f"{FINDING_SOURCE_REF}:{_uuid7()}",
        seeds=seeds,
    )
    reconciled = finding_service.reconcile_partition(
        session,
        project_id=project_id,
        source=FINDING_SOURCE,
        source_ref=FINDING_SOURCE_REF,
        seen_fingerprints={seed.fingerprint for seed in seeds},
        author=author,
        close_after_misses=CLOSE_AFTER_MISSES,
    )
    result: dict[str, int | bool] = {
        "catalog": True,
        "issues": len(issues),
        "created": ingested.created,
        "updated": ingested.updated,
        "resolved": reconciled["resolved"],
        "reopened": reconciled["reopened"],
    }
    activity_service.emit_for_write(
        session,
        project_id,
        "story.persona_health_synced",
        author,
        scope_kind="project",
        scope_id=project_slug,
        payload=result,
        summary=f"Story personas: {len(issues)} issue(s) for {project_slug}",
    )
    return result
