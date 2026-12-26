"""Секции историй — реестр продуктовых модулей и привязка истории к секции.

ADO-143. До этого секция выводилась из прозы нарратива и на нелатинском
корпусе не выводилась никогда. Здесь она становится хранимой сущностью с
человеческим названием и явным порядком.

Caller owns the transaction.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from cod_doc.domain.entities import EntityKind, StoryLinkKind, StoryRelation, StorySection
from cod_doc.infra import ordering
from cod_doc.infra.models import (
    DocumentModel,
    PlanModel,
    StoryLinkModel,
    StorySectionModel,
    TaskModel,
    UserStoryModel,
)
from cod_doc.infra.repositories import StorySectionRepository
from cod_doc.services import activity_service, plan_service, task_service, validation
from cod_doc.services import revision_service as rev
from cod_doc.services.doc_errors import DocumentNotFoundError
from cod_doc.services.serializers import story_section_to_dict

from ._internals import _diff, _require_story
from ._types import (
    SectionAlreadyExistsError,
    SectionHasStoriesError,
    SectionMerge,
    SectionNotFoundError,
)

if TYPE_CHECKING:
    from collections.abc import Mapping
    from types import EllipsisType

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def _require_section(session: Session, project_id: ProjectId, key: str) -> StorySectionModel:
    model = session.scalars(
        select(StorySectionModel).where(
            StorySectionModel.project_id == project_id, StorySectionModel.key == key
        )
    ).one_or_none()
    if model is None:
        raise SectionNotFoundError(key)
    return model


def _snapshot(session: Session, model: StorySectionModel) -> StorySection:
    section = StorySectionRepository(session).get(model.row_id)
    assert section is not None
    return section


def _clean(value: str | None) -> str | None:
    """Пустая строка и пробелы — «поле не задано»."""
    return (value or "").strip() or None


def _spec_doc(session: Session, project_id: ProjectId, doc_key: str | None) -> DocumentModel | None:
    if (key := _clean(doc_key)) is None:
        return None
    doc = session.scalars(
        select(DocumentModel).where(
            DocumentModel.project_id == project_id, DocumentModel.doc_key == key
        )
    ).one_or_none()
    if doc is None:
        raise DocumentNotFoundError(f"document {key!r}")
    return doc


def _journal(fields: Mapping[str, object]) -> dict[str, object]:
    """Поля для ревизии: вместо ключа документа — ``<set>``.

    Ревизия уезжает на другие реплики, а документ могут закрыть уже после записи.
    Настоящий ключ — в payload события: он local.
    """
    return {**fields, "spec_doc_key": "<set>" if fields["spec_doc_key"] else None}


def create_section(
    session: Session,
    *,
    project_id: ProjectId,
    key: str,
    title: str,
    position: int | None = None,
    responsibility: str | None = None,
    out_of_scope: str | None = None,
    spec_doc_key: str | None = None,
    author: str,
    reason: str | None = None,
) -> StorySection:
    """Завести секцию. ``position`` по умолчанию — в конец списка.

    ADO-160: все три проверки живут в ``services/validation/structural.py``
    рядом с ``validate_story_section_key`` и бросают ``ValidationError`` с
    кодом (``US-002`` / ``US-003`` / ``US-004``). Код — это контракт: по
    нему поверхности маршрутизируют отказ, тогда как голый ``ValueError``
    неотличим от любого другого и заставляет разбирать текст сообщения.
    """
    validation.validate_story_section_key(key)
    validation.validate_story_section_title(title)
    if position is not None:
        validation.validate_story_section_position(position)
    repo = StorySectionRepository(session)
    if repo.get_by_key(project_id, key) is not None:
        raise SectionAlreadyExistsError(key)
    spec_doc = _spec_doc(session, project_id, spec_doc_key)

    claimed = position if position is not None else repo.next_position(project_id)
    section = repo.add(
        StorySection(
            project_id=project_id,
            key=key,
            title=title,
            position=claimed,
            # CLO-004: один ранг между соседями; position — advisory-число.
            rank=ordering.insert_rank(
                session,
                StorySectionModel,
                position=claimed,
                tie=("key", key),
                project_id=project_id,
            ),
            responsibility=_clean(responsibility),
            out_of_scope=_clean(out_of_scope),
            spec_doc_id=spec_doc.row_id if spec_doc else None,
        )
    )
    session.flush()
    assert section.row_id is not None

    # Адрес ревизии — пара (entity_kind, entity_id). У story_section своя
    # нумерация row_id, поэтому под STORY её писать нельзя: секция row_id=1
    # оказалась бы в истории истории row_id=1.
    rev.write(
        session,
        project_id=project_id,
        entity_kind=EntityKind.STORY_SECTION,
        entity_id=section.row_id,
        author=author,
        diff=_diff("create_section", **_journal(story_section_to_dict(section))),
        reason=reason or "create_section",
    )
    activity_service.emit_for_write(
        session,
        project_id,
        "story.section_created",
        author,
        scope_kind=EntityKind.STORY_SECTION.value,
        scope_id=key,
        payload={
            "key": key,
            "title": title,
            "position": section.position,
            "spec_doc_key": section.spec_doc_key,
        },
        summary=f"Story section {key} created",
    )
    return section


def list_sections(session: Session, project_id: ProjectId) -> list[StorySection]:
    return StorySectionRepository(session).list_for_project(project_id)


def get_section(session: Session, project_id: ProjectId, key: str) -> StorySection | None:
    return StorySectionRepository(session).get_by_key(project_id, key)


def sections_by_id(session: Session, project_id: ProjectId) -> dict[int, StorySection]:
    """``row_id → секция`` для проекта.

    ADO-159. Этот резолв разъехался по пяти местам — дважды в
    ``story_tools``, в ``cli/story/cmd_show``, в веб-странице историй и в
    ``crud.create``. Каждая копия писала свой вариант: где-то ``if row_id is
    not None``, где-то без; где-то словарь, где-то линейный поиск с ``break``.
    Один вход дешевле, чем следить за пятью.
    """
    return {
        sec.row_id: sec
        for sec in StorySectionRepository(session).list_for_project(project_id)
        if sec.row_id is not None
    }


def get_section_by_id(
    session: Session, row_id: int, *, project_id: ProjectId
) -> StorySection | None:
    """Одна секция по ``row_id`` — одной строкой, без чтения всего проекта.

    ADO-159. ``story show`` показывает секцию ровно одной истории, а до этого
    ради неё выгружались все секции проекта: сперва линейным перебором с
    ``break``, потом — словарём ``sections_by_id``. Число прочитанных строк
    от замены перебора на словарь не изменилось, и второй пункт acceptance
    так и остался невыполненным.

    ``sections_by_id`` остаётся для тех, кому секции нужны пачкой (список
    историй, MCP-выдача): там один запрос на всю страницу дешевле, чем
    точечный на каждую строку.

    ``project_id`` обязателен (STO-024): секция чужого проекта — ``None``, как
    и несуществующая, а не утечка через голый ``row_id``.
    """
    section = StorySectionRepository(session).get(row_id)
    if section is None or section.project_id != project_id:
        return None
    return section


def section_keys(session: Session, project_id: ProjectId) -> dict[int, str]:
    """``row_id → ключ секции``: то, что нужно всем поверхностям.

    Ключ, а не ``row_id``, — единственная форма секции, пригодная для
    журнала: ``row_id`` ничего не значит для читателя, а
    ``ON DELETE SET NULL`` гарантирует, что ссылка однажды повиснет.
    """
    return {row_id: sec.key for row_id, sec in sections_by_id(session, project_id).items()}


def assign_section(
    session: Session,
    *,
    project_id: ProjectId,
    story_id: str,
    key: str | None,
    author: str,
    reason: str | None = None,
) -> StorySection | None:
    """Привязать историю к секции; ``key=None`` — снять привязку.

    Реализующие задачи истории, что лежат в потоковом плане, переезжают в секцию
    нового модуля; задачи обычных планов и отвязка истории их не двигают (COR-032).

    Возвращает секцию, к которой история привязана после вызова (или ``None``).
    Идемпотентно: повторная привязка к той же секции не пишет ни ревизию, ни
    событие — как ``update_status`` и ``set_criterion_met``.
    """
    model = _require_story(session, story_id, project_id=project_id)
    repo = StorySectionRepository(session)

    new_section: StorySection | None = None
    if key is not None:
        # Пустой ключ — промах, как в ``create`` (validate_story_section_key).
        new_section = repo.get_by_key(model.project_id, key) if key else None
        if new_section is None:
            raise SectionNotFoundError(key)

    new_id = new_section.row_id if new_section is not None else None
    old_id = model.section_id
    if old_id == new_id:
        return new_section

    old_key: str | None = None
    if old_id is not None:
        previous = repo.get(old_id)
        old_key = previous.key if previous is not None else None

    model.section_id = new_id
    model.last_updated = datetime.now(UTC)
    session.flush()

    rev.write(
        session,
        project_id=model.project_id,
        entity_kind=EntityKind.STORY,
        entity_id=model.row_id,
        author=author,
        diff=_diff("section", old=old_key, new=key),
        reason=reason,
    )
    activity_service.emit_for_write(
        session,
        model.project_id,
        "story.section_changed",
        author,
        scope_kind="story",
        scope_id=story_id,
        payload={"old_section": old_key, "new_section": key},
        summary=f"Story {story_id}: section {old_key} → {key}",
    )
    if key is not None:
        _move_stream_tasks(
            session,
            model,
            key,
            author=author,
            reason=reason or f"story {story_id}: section {old_key} → {key}",
        )
    return new_section


def _move_stream_tasks(
    session: Session, story: UserStoryModel, key: str, *, author: str, reason: str
) -> None:
    task_ids = session.scalars(
        select(TaskModel.task_id)
        .join(StoryLinkModel, StoryLinkModel.to_ref == TaskModel.task_id)
        .join(PlanModel, PlanModel.row_id == TaskModel.plan_id)
        .where(
            StoryLinkModel.story_id == story.row_id,
            StoryLinkModel.to_kind == StoryLinkKind.TASK.value,
            StoryLinkModel.relation == StoryRelation.IMPLEMENTED_BY.value,
            TaskModel.project_id == story.project_id,
            PlanModel.scope == plan_service.STREAM_SCOPE,
        )
        .order_by(TaskModel.task_id)
    ).all()
    if not task_ids:
        return
    target = plan_service.ensure_module_section(
        session, project_id=story.project_id, module_key=key, author=author
    )
    assert target.row_id is not None
    for task_id in task_ids:
        task_service.move_to_section(
            session,
            project_id=story.project_id,
            task_id=task_id,
            new_section_id=target.row_id,
            author=author,
            reason=reason,
        )


def update_section(
    session: Session,
    *,
    project_id: ProjectId,
    key: str,
    title: str | EllipsisType = ...,
    responsibility: str | EllipsisType | None = ...,
    out_of_scope: str | EllipsisType | None = ...,
    spec_doc_key: str | EllipsisType | None = ...,
    author: str,
    reason: str | None = None,
) -> StorySection:
    """Поправить название и границы модуля; ``key`` неизменен.

    ``...`` — не трогать поле, ``None`` и пустая строка — очистить (кроме
    ``title``). Без фактических изменений не пишет ни ревизию, ни событие.
    """
    model = _require_section(session, project_id, key)
    before: Mapping[str, object] = story_section_to_dict(_snapshot(session, model))
    # Все отказы — до первой правки: иначе пойманная ошибка оставила бы её без ревизии.
    if title is not ...:
        validation.validate_story_section_title(title)
    new_doc = (
        model.spec_doc if spec_doc_key is ... else _spec_doc(session, project_id, spec_doc_key)
    )
    if title is not ...:
        model.title = title
    if responsibility is not ...:
        model.responsibility = _clean(responsibility)
    if out_of_scope is not ...:
        model.out_of_scope = _clean(out_of_scope)
    model.spec_doc = new_doc
    session.flush()

    section = _snapshot(session, model)
    after: Mapping[str, object] = story_section_to_dict(section)
    changes = {f: {"from": before[f], "to": after[f]} for f in after if after[f] != before[f]}
    if not changes:
        return section

    shipped_before, shipped_after = _journal(before), _journal(after)
    journal = {f: {"from": shipped_before[f], "to": shipped_after[f]} for f in changes}
    activity_service.write_revision_and_emit_event(
        session,
        project_id=project_id,
        entity_kind=EntityKind.STORY_SECTION,
        entity_id=model.row_id,
        author=author,
        diff=_diff("update_section", key=key, changes=journal),
        reason=reason or "update_section",
        activity_kind="story.section_updated",
        activity_scope_kind=EntityKind.STORY_SECTION.value,
        activity_scope_id=key,
        activity_payload={"key": key, "changes": changes},
        activity_summary=f"Story section {key} updated: {', '.join(changes)}",
    )
    return section


def merge_sections(
    session: Session,
    *,
    project_id: ProjectId,
    source_key: str,
    target_key: str,
    author: str,
    reason: str | None = None,
) -> SectionMerge:
    """Перенести истории и задачи потока ``source`` в ``target`` и удалить ``source``.

    Границы ``target`` не меняются; границы ``source`` остаются в результате и
    в ревизии — перенести нужное решает вызывающий.
    """
    source = _require_section(session, project_id, source_key)
    target = _require_section(session, project_id, target_key)
    if source is target:
        raise ValueError(f"section {source_key!r} cannot be merged into itself")

    moved = list(
        session.scalars(
            select(UserStoryModel.story_id)
            .where(UserStoryModel.section_id == source.row_id)
            .order_by(UserStoryModel.story_id)
        )
    )
    for story_id in moved:
        assign_section(
            session,
            project_id=project_id,
            story_id=story_id,
            key=target_key,
            author=author,
            reason=reason or f"merge section {source_key} → {target_key}",
        )
    plan_service.remove_module_sections(
        session,
        project_id=project_id,
        module_key=source_key,
        into=target_key,
        author=author,
        reason=reason or f"merge section {source_key} → {target_key}",
    )
    removed = _remove(
        session,
        source,
        op="merge_section",
        event="story.section_merged",
        summary=f"Story section {source_key} merged into {target_key} ({len(moved)} stories)",
        author=author,
        reason=reason,
        into=target_key,
        moved_story_ids=moved,
    )
    return SectionMerge(_snapshot(session, target), removed, moved)


def delete_section(
    session: Session,
    *,
    project_id: ProjectId,
    key: str,
    author: str,
    reason: str | None = None,
) -> StorySection:
    """Удалить пустой модуль вместе с его пустой секцией потокового плана.

    Есть истории — ``SectionHasStoriesError``, есть задачи в секции потока —
    ``plan_service.ModuleHasTasksError``; обе ошибки несут число.
    """
    model = _require_section(session, project_id, key)
    count = session.scalar(
        select(func.count())
        .select_from(UserStoryModel)
        .where(UserStoryModel.section_id == model.row_id)
    )
    if count:
        raise SectionHasStoriesError(key, count)
    plan_service.remove_module_sections(
        session,
        project_id=project_id,
        module_key=key,
        author=author,
        reason=reason or f"delete section {key}",
    )
    return _remove(
        session,
        model,
        op="delete_section",
        event="story.section_deleted",
        summary=f"Story section {key} deleted",
        author=author,
        reason=reason,
    )


def _remove(
    session: Session,
    model: StorySectionModel,
    *,
    op: str,
    event: str,
    summary: str,
    author: str,
    reason: str | None,
    **extra: object,
) -> StorySection:
    """Ревизия со снимком, событие, затем удаление строки; вернуть снимок.

    Ревизия — до удаления (как ``plan_service.delete_section``): синхронизация
    решает, уезжает ли она, по живой строке.
    """
    section = _snapshot(session, model)
    fields = {**story_section_to_dict(section), **extra}
    activity_service.write_revision_and_emit_event(
        session,
        project_id=model.project_id,
        entity_kind=EntityKind.STORY_SECTION,
        entity_id=model.row_id,
        author=author,
        diff=_diff(op, **_journal(fields)),
        reason=reason or op,
        activity_kind=event,
        activity_scope_kind=EntityKind.STORY_SECTION.value,
        activity_scope_id=section.key,
        activity_payload=fields,
        activity_summary=summary,
    )
    session.delete(model)
    session.flush()
    return section
