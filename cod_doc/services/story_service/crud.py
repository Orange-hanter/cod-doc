"""Story CRUD + status update + listing reads."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from cod_doc.domain.entities import (
    EntityKind,
    Priority,
    StoryAcceptance,
    StoryLink,
    StoryLinkKind,
    StoryRelation,
    Task,
    UserStory,
    UserStoryStatus,
)
from cod_doc.domain.relation_types import PERSONA_EDGE_TYPES
from cod_doc.infra.models import (
    RelationModel,
    StoryAcceptanceModel,
    StoryLinkModel,
    TaskModel,
    UserStoryModel,
)
from cod_doc.infra.repositories import (
    StoryAcceptanceRepository,
    StoryLinkRepository,
    StorySectionRepository,
    TaskRepository,
    UserStoryRepository,
)
from cod_doc.infra.sql_helpers import is_unique_violation
from cod_doc.services import (
    activity_service,
    persona_lookup,
    queue_service,
    search_service,
    story_status_machine,
    story_verification_service,
    validation,
)
from cod_doc.services import revision_service as rev
from cod_doc.services.sync_service import leases

from ._internals import _diff, _require_story
from ._types import SectionNotFoundError, StoryAlreadyExistsError, StoryPersonasError
from .personas import _resolve, set_personas

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def create(
    session: Session,
    *,
    project_id: ProjectId,
    story_id: str,
    narrative: str,
    priority: Priority,
    author: str,
    acted_by: Sequence[str] | None = None,
    concerns: Sequence[str] | None = None,
    status: UserStoryStatus = UserStoryStatus.DRAFT,
    acceptance: list[str] | None = None,
    section_key: str | None = None,
    reason: str | None = None,
) -> UserStory:
    """Persist a story (+ optional acceptance criteria) and write its initial revision.

    ADO-159: секция принимается КЛЮЧОМ, а не ``row_id``. Резолв был у
    каждого вызывающего свой, а в журнал уезжало целое число — при
    том что всё остальное в том же diff человекочитаемо. ``row_id``
    теряет смысл при переименовании секции, а ``ON DELETE SET NULL``
    гарантирует, что ссылка однажды повиснет; `revision_revert` эти
    diff'ы проигрывает.

    PER-005 (RFC 42 §3.4): роли — ``acted_by``/``concerns`` через
    ``set_personas`` в той же транзакции. С PER-015 свободного текста роли нет:
    исполнитель обязателен и берётся из справочника. Пустой справочник — отказ с
    командой, которая его заводит, а не роль, созданная молча.
    """
    story_status_machine.validate_initial(status)
    if not persona_lookup.all_for_project(session, project_id):
        raise StoryPersonasError(
            f"{story_id}: справочник ролей проекта пуст — заведите роль: "
            "cod-doc persona create (MCP persona_create), затем укажите её в acted_by"
        )
    if not acted_by:
        raise StoryPersonasError(f"{story_id}: нужен исполнитель — acted_by (роль справочника)")
    if not leases.is_provisional(story_id):  # next_story_id без аренды (CLO-030)
        validation.validate_story_id(story_id)
    if (
        session.execute(
            select(UserStoryModel.row_id).where(
                UserStoryModel.project_id == project_id, UserStoryModel.story_id == story_id
            )
        ).scalar_one_or_none()
        is not None
    ):
        raise StoryAlreadyExistsError(story_id)

    section_id: int | None = None
    if section_key is not None:
        # Пустой ключ секцией не бывает (validate_story_section_key) — тот же
        # промах, а не ошибка аргумента из репозитория.
        section = (
            StorySectionRepository(session).get_by_key(project_id, section_key)
            if section_key
            else None
        )
        if section is None:
            raise SectionNotFoundError(section_key)
        section_id = section.row_id

    now = datetime.now(UTC)
    try:
        story = UserStoryRepository(session).add(
            UserStory(
                project_id=project_id,
                story_id=story_id,
                narrative=narrative,
                status=status,
                priority=priority,
                created=now,
                last_updated=now,
                section_id=section_id,
            )
        )
    except IntegrityError as exc:
        # Проверка выше и INSERT — не одна операция: параллельный писатель
        # успевает занять тот же story_id, и тогда срабатывает UNIQUE из
        # 0047. Это тот же отказ, что и у проверки. Savepoint не берём
        # (STO-022): транзакцию откатывает вызывающий. Прочие нарушения
        # целостности не маскируем.
        if not _is_story_id_conflict(exc):
            raise
        raise StoryAlreadyExistsError(story_id) from exc
    assert story.row_id is not None

    if acceptance:
        for i, criterion in enumerate(acceptance):
            session.add(
                StoryAcceptanceModel(
                    story_id=story.row_id,
                    position=i,
                    criterion=criterion,
                    met=False,
                )
            )
        session.flush()

    story_model = session.get_one(UserStoryModel, story.row_id)
    entered = queue_service.enter(session, story_model)
    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.STORY,
        entity_id=story.row_id,
        author=author,
        diff=_diff(
            "create",
            story_id=story_id,
            status=status.value,
            acceptance_count=len(acceptance or []),
            section=section_key,
            **entered,
        ),
        reason=reason or "create",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "story.created",
        author,
        scope_kind="story",
        scope_id=story_id,
        payload={
            "status": status.value,
            "acceptance_count": len(acceptance or []),
            "priority": priority.value,
            "section": section_key,
            **entered,
        },
        summary=f"Story {story_id} created",
    )
    # CUR-012: keep the FTS index current without a manual reindex.
    search_service.index_story(session, story_model)
    set_personas(
        session,
        project_id=project_id,
        story_id=story_id,
        acted_by=acted_by,
        concerns=concerns or [],
        author=author,
    )
    return story


def _is_story_id_conflict(exc: IntegrityError) -> bool:
    """Нарушен именно UNIQUE(project_id, story_id), а не внешний ключ или CHECK."""
    return is_unique_violation(
        exc,
        constraint="uq_user_story_project_story_id",
        table="user_story",
        columns=("project_id", "story_id"),
    )


def get(session: Session, story_id: str, *, project_id: ProjectId) -> UserStory | None:
    """История проекта; закреплённый провизорный ``US-~xxxx`` — по алиасу (CLO-030)."""
    repo = UserStoryRepository(session)
    found = repo.get_by_story_id(story_id, project_id=project_id)
    if found is None:
        current = leases.current_id(session, project_id, "user_story", story_id)
        if current is not None:
            found = repo.get_by_story_id(current, project_id=project_id)
    return found


def list_for_project(
    session: Session, project_id: ProjectId, *, persona: str | None = None
) -> list[UserStory]:
    """Истории проекта; ``persona`` (ключ, название или алиас) — только те, где роль
    исполнитель или адресат. Неизвестная роль — ``StoryPersonasError`` с похожими."""
    stories = UserStoryRepository(session).list_for_project(project_id)
    if persona is None:
        return stories
    role = _resolve(session, project_id, [persona])[0]
    hits = set(
        session.execute(
            select(UserStoryModel.story_id)
            .join(RelationModel, RelationModel.from_uid == UserStoryModel.uid)
            .where(
                UserStoryModel.project_id == project_id,
                RelationModel.project_id == project_id,
                RelationModel.to_uid == role.uid,
                RelationModel.type.in_(PERSONA_EDGE_TYPES),
            )
        ).scalars()
    )
    return [s for s in stories if s.story_id in hits]


def next_story_id(session: Session, project_id: ProjectId, prefix: str = "US") -> str:
    """Auto-numbered story_id (e.g. ``US-007``) for a project + prefix.

    Used by AI-driven story generation flows where the LLM proposes drafts
    and the route persists them with sequential ids.

    CLO-030: с настроенным remote — номер из аренды или провизорный ``US-~xxxx``
    с ``SYNC-107`` (номер выдаётся под создание, остаток тратится).
    """
    if leases.enabled(session, project_id):
        return leases.lease_number(session, project_id, prefix, kind="user_story")
    # ``%`` и ``_`` в префиксе — метасимволы LIKE; экранируем, как regex ниже.
    like_prefix = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = session.execute(
        select(UserStoryModel.story_id).where(
            UserStoryModel.project_id == project_id,
            UserStoryModel.story_id.like(f"{like_prefix}-%", escape="\\"),
        )
    ).scalars()
    pat = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    max_n = 0
    for sid in rows:
        m = pat.match(sid)
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"{prefix}-{max_n + 1:03d}"


def list_acceptance(
    session: Session, story_id: str, *, project_id: ProjectId
) -> list[StoryAcceptance]:
    model = _require_story(session, story_id, project_id=project_id)
    return StoryAcceptanceRepository(session).list_for_story(model.row_id)


def list_links(session: Session, story_id: str, *, project_id: ProjectId) -> list[StoryLink]:
    model = _require_story(session, story_id, project_id=project_id)
    return StoryLinkRepository(session).list_for_story(model.row_id)


def list_tasks(session: Session, story_id: str, *, project_id: ProjectId) -> list[Task]:
    """Tasks linked to the story via `implemented_by` relation."""
    model = _require_story(session, story_id, project_id=project_id)
    stmt = (
        select(TaskModel)
        .join(StoryLinkModel, StoryLinkModel.to_ref == TaskModel.task_id)
        .where(
            StoryLinkModel.story_id == model.row_id,
            StoryLinkModel.to_kind == StoryLinkKind.TASK.value,
            StoryLinkModel.relation == StoryRelation.IMPLEMENTED_BY.value,
            TaskModel.project_id == model.project_id,
        )
        .order_by(TaskModel.task_id)
    )
    repo = TaskRepository(session)
    return [repo.to_domain(m) for m in session.execute(stmt).scalars()]


def require_scenarios_pass(session: Session, project_id: ProjectId, story_id: str) -> None:
    """COR-047: каждый сценарий истории подтверждён и пройден на нынешнем тексте."""
    found = story_verification_service.get(
        session, project_id=project_id, story_id=story_id
    ).blockers()
    if found:
        listed = "; ".join(f"{sid} — {', '.join(why)}" for sid, why in found)
        raise story_status_machine.StoryStatusError(f"{story_id} нельзя принять: {listed}")


def update_status(
    session: Session,
    *,
    project_id: ProjectId,
    story_id: str,
    new_status: UserStoryStatus,
    author: str,
    reason: str | None = None,
    expected_parent_revision_id: str | object | None = rev.NO_PARENT_CHECK,
) -> UserStory:
    """Сменить состояние по ``story_status_machine``; то же состояние ничего не пишет."""
    model = _require_story(session, story_id, project_id=project_id)
    old_status = model.status
    if old_status == new_status.value:
        s = UserStoryRepository(session).get_by_story_id(story_id, project_id=project_id)
        assert s is not None
        return s
    story_status_machine.validate_transition(
        UserStoryStatus(old_status), new_status, author=author, reason=reason
    )
    if (old_status, new_status) == (UserStoryStatus.IN_REVIEW, UserStoryStatus.ACCEPTED):
        require_scenarios_pass(session, project_id, story_id)

    model.status = new_status.value
    model.last_updated = datetime.now(UTC)
    entered = queue_service.enter(session, model)
    session.flush()

    rev.write(
        session,
        project_id=model.project_id,
        entity_kind=EntityKind.STORY,
        entity_id=model.row_id,
        author=author,
        diff=_diff("status", old=old_status, new=new_status.value, **entered),
        reason=reason,
        expected_parent_revision_id=expected_parent_revision_id,
    )
    activity_service.emit_for_write(
        session,
        model.project_id,
        "story.status_changed",
        author,
        scope_kind="story",
        scope_id=story_id,
        payload={
            "old_status": old_status,
            "new_status": new_status.value,
            "reason": reason,
            **entered,
        },
        summary=f"Story {story_id}: {old_status} → {new_status.value}",
    )
    search_service.index_story(session, model)
    s = UserStoryRepository(session).get(model.row_id)
    assert s is not None
    return s


def set_narrative(
    session: Session, *, project_id: ProjectId, story_id: str, narrative: str, author: str
) -> bool:
    """Заменить нарратив истории; тот же текст ничего не пишет. ``True`` — нарратив изменён.

    PER-007: пока единственный вызывающий — нормализатор ролей (переписывание
    правила системы в «Система должна …», RFC 42 §3.6).
    """
    model = _require_story(session, story_id, project_id=project_id)
    if not narrative.strip():
        raise validation.ValidationError("story_narrative_empty", f"{story_id}: пустой нарратив")
    old = model.narrative
    if old == narrative:
        return False
    model.narrative = narrative
    model.last_updated = datetime.now(UTC)
    session.flush()
    activity_service.write_revision_and_emit_event(
        session,
        project_id=project_id,
        entity_kind=EntityKind.STORY,
        entity_id=model.row_id,
        author=author,
        diff=_diff("narrative", old=old, new=narrative),
        reason=None,
        activity_kind="story.narrative_changed",
        activity_scope_kind="story",
        activity_scope_id=model.story_id,
        activity_payload={"old_narrative": old, "new_narrative": narrative},
        activity_summary=f"Story {model.story_id}: narrative rewritten",
    )
    search_service.index_story(session, model)
    return True
