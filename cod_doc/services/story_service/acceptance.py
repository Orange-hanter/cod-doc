"""Acceptance criteria — append, edit text, remove, supersede, toggle met.

``position`` — адрес критерия (``<story_id>#<position>`` в ссылках сценариев и
в CLI/MCP), а не индекс: правка текста его не трогает, удаление не
перенумеровывает соседей.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from cod_doc.domain.entities import EntityKind, StoryAcceptance
from cod_doc.domain.relations import RefKind
from cod_doc.infra import ordering
from cod_doc.infra.models import RevisionModel, StoryAcceptanceModel, UserStoryModel
from cod_doc.infra.repositories import StoryAcceptanceRepository
from cod_doc.services import activity_service, entity_events, search_service
from cod_doc.services import revision_service as rev

from ._internals import _diff, _require_story
from ._types import AcceptanceNotFoundError

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def next_position(session: Session, story_row_id: int, *, project_id: ProjectId) -> int:
    """Следующий свободный адрес критерия: больше любого когда-либо выданного.

    Удалённый номер не выдаётся повторно: иначе строковая ссылка сценария
    ``<story_id>#<position>`` на удалённый критерий молча перевесилась бы на
    новый. Отдельного счётчика в схеме нет, поэтому удалённые номера берутся из
    ревизий ``remove_criterion`` той же истории — там они и записаны.
    """
    live = session.execute(
        select(func.max(StoryAcceptanceModel.position)).where(
            StoryAcceptanceModel.story_id == story_row_id
        )
    ).scalar_one_or_none()
    highest = -1 if live is None else live
    # Фильтр по тексту diff в SQL: читаются только ревизии удаления, а не вся
    # история истории (её правки статуса и нарратива сюда не нужны).
    removed_diffs = session.execute(
        select(RevisionModel.diff).where(
            RevisionModel.project_id == project_id,
            RevisionModel.entity_kind == EntityKind.STORY.value,
            RevisionModel.entity_id == story_row_id,
            RevisionModel.diff.contains('"remove_criterion"'),
        )
    ).scalars()
    for raw in removed_diffs:
        try:
            diff = json.loads(raw)
        except ValueError:
            continue
        if diff.get("op") == "remove_criterion" and isinstance(diff.get("position"), int):
            highest = max(highest, diff["position"])
    return highest + 1


def add_criterion(
    session: Session,
    *,
    project_id: ProjectId,
    story_id: str,
    criterion: str,
    author: str,
    reason: str | None = None,
) -> StoryAcceptance:
    model = _require_story(session, story_id, project_id=project_id)
    repo = StoryAcceptanceRepository(session)
    next_pos = next_position(session, model.row_id, project_id=model.project_id)

    # CLO-004: ранг после последнего критерия, остальные не трогаются.
    # ``position`` — адрес критерия (``set_criterion_met``, ``<story_id>#<position>``
    # в ссылках сценариев), поэтому остаётся append-счётчиком, а не индексом,
    # и удалённый номер не переиспользуется (``next_position``).
    ac = repo.add(
        StoryAcceptance(
            story_id=model.row_id,
            position=next_pos,
            criterion=criterion,
            met=False,
            rank=ordering.insert_rank(session, StoryAcceptanceModel, story_id=model.row_id),
        )
    )
    model.last_updated = datetime.now(UTC)
    session.flush()

    rev.write(
        session,
        project_id=model.project_id,
        entity_kind=EntityKind.STORY,
        entity_id=model.row_id,
        author=author,
        diff=_diff("add_criterion", position=next_pos, criterion=criterion),
        reason=reason,
    )
    activity_service.emit_for_write(
        session,
        model.project_id,
        "story.criterion_added",
        author,
        scope_kind="story",
        scope_id=story_id,
        payload={"position": next_pos, "criterion": criterion},
        summary=f"Story {story_id}: criterion added at position {next_pos}",
    )
    # CUR-012: acceptance criteria are part of the story's indexed body.
    search_service.index_story(session, model)
    return ac


def _require_criterion(
    session: Session, story_row_id: int, story_id: str, position: int
) -> StoryAcceptanceModel:
    stmt = select(StoryAcceptanceModel).where(
        StoryAcceptanceModel.story_id == story_row_id,
        StoryAcceptanceModel.position == position,
    )
    ac_model = session.execute(stmt).scalar_one_or_none()
    if ac_model is None:
        raise AcceptanceNotFoundError(f"{story_id} position={position}")
    return ac_model


def update_criterion(
    session: Session,
    *,
    project_id: ProjectId,
    story_id: str,
    position: int,
    criterion: str,
    author: str,
    reason: str | None = None,
) -> StoryAcceptance:
    """Заменить текст критерия на месте: ``position`` и ``met`` сохраняются.

    Отметка ``met`` не сбрасывается: переформулировка не отменяет приёмку сама по
    себе; если смысл поменялся, отметку снимают ``set_criterion_met(met=False)``.
    Тот же текст — no-op без ревизии, как повторный ``set_criterion_met``.
    """
    text = criterion.strip()
    if not text:
        raise ValueError("criterion must be a non-empty string")
    model = _require_story(session, story_id, project_id=project_id)
    ac_model = _require_criterion(session, model.row_id, story_id, position)
    if ac_model.criterion == text:
        return StoryAcceptanceRepository(session)._to_domain(ac_model)

    old = ac_model.criterion
    ac_model.criterion = text
    model.last_updated = datetime.now(UTC)
    session.flush()

    rev.write(
        session,
        project_id=model.project_id,
        entity_kind=EntityKind.STORY,
        entity_id=model.row_id,
        author=author,
        diff=_diff("update_criterion", position=position, old=old, new=text),
        reason=reason,
    )
    activity_service.emit_for_write(
        session,
        model.project_id,
        "story.criterion_updated",
        author,
        scope_kind="story",
        scope_id=story_id,
        payload={"position": position, "old": old, "criterion": text},
        summary=f"Story {story_id}: criterion {position} reworded",
    )
    search_service.index_story(session, model)
    return StoryAcceptanceRepository(session)._to_domain(ac_model)


def remove_criterion(
    session: Session,
    *,
    project_id: ProjectId,
    story_id: str,
    position: int,
    author: str,
    reason: str | None = None,
) -> StoryAcceptance:
    """Удалить критерий; возвращает его состояние до удаления.

    Соседи не перенумеровываются: ``position`` — адрес, на него ссылаются
    сценарии (``<story_id>#<position>``), и сдвиг молча перевесил бы их на
    чужой критерий. Рёбра ``relation`` на критерий снимает подписчик
    ``EntityDeleted``. Ревизия висит на истории (живой владелец) и несёт
    удалённый текст в diff — содержимое восстановимо руками.
    """
    model = _require_story(session, story_id, project_id=project_id)
    ac_model = _require_criterion(session, model.row_id, story_id, position)
    # DEBT-022: критерий, который заменяет снятые, не удаляется молча — их
    # ``superseded_by`` повис бы на пустом адресе. Сначала перевесить или вернуть в силу.
    referrers = _superseded_referrers(session, project_id, f"{story_id}#{position}")
    if referrers:
        raise ValueError(
            f"{story_id}#{position} replaces superseded criteria {', '.join(referrers)}; "
            "re-point or reinstate them first"
        )
    removed = StoryAcceptanceRepository(session)._to_domain(ac_model)

    entity_events.publish_deleted(
        session,
        project_id,
        RefKind.CRITERION,
        ac_model.uid,
        key=f"{story_id}#{position}",
        author=author,
    )
    session.delete(ac_model)
    model.last_updated = datetime.now(UTC)
    session.flush()

    rev.write(
        session,
        project_id=model.project_id,
        entity_kind=EntityKind.STORY,
        entity_id=model.row_id,
        author=author,
        diff=_diff(
            "remove_criterion", position=position, criterion=removed.criterion, met=removed.met
        ),
        reason=reason,
    )
    activity_service.emit_for_write(
        session,
        model.project_id,
        "story.criterion_removed",
        author,
        scope_kind="story",
        scope_id=story_id,
        payload={"position": position, "criterion": removed.criterion, "met": removed.met},
        summary=f"Story {story_id}: criterion {position} removed",
    )
    search_service.index_story(session, model)
    return removed


def _validate_replacement(
    session: Session, *, project_id: ProjectId, story_id: str, position: int, ref: str
) -> str:
    """Проверить адрес замены: ``<story_id>#<position>`` или ``<story_id>`` того же проекта.

    Ссылка на несуществующую историю или критерий отвергается — иначе
    «заменён» указывало бы в пустоту, и проверить замену было бы нечем.
    Замена критерия самим собой — ошибка, а не no-op. Целью может быть только
    действующий критерий: иначе два критерия, снятые друг другом, оба выпали
    бы из покрытия, и история стала бы ``ready_for_review`` без единого обязательства.
    Раз цель всегда действующая, цикл замен собрать нельзя.
    """
    ref = ref.strip()
    target_story, sep, pos_text = ref.partition("#")
    # isdecimal + isascii: ``isdigit`` пропускает «²», на котором падает ``int``.
    if not target_story or (sep and not (pos_text.isascii() and pos_text.isdecimal())):
        raise ValueError(
            f"superseded_by must be '<story_id>' or '<story_id>#<position>', got {ref!r}"
        )
    target = _require_story(session, target_story, project_id=project_id)
    if not sep:
        # «Перенесён в свою же историю» — не замена, а выход из покрытия без
        # следа: так критерий тихо снимался бы, никуда не переехав.
        if target.story_id == story_id:
            raise ValueError(
                f"{story_id}#{position} cannot be superseded by its own story; "
                f"point at the replacing criterion ({story_id}#<position>) or another story"
            )
        return target.story_id
    target_pos = int(pos_text)
    if target.story_id == story_id and target_pos == position:
        raise ValueError(f"criterion {story_id}#{position} cannot supersede itself")
    target_ac = _require_criterion(session, target.row_id, target.story_id, target_pos)
    if target_ac.superseded_by is not None:
        raise ValueError(
            f"{target.story_id}#{target_pos} is itself superseded by "
            f"{target_ac.superseded_by}: point at the criterion in force"
        )
    return f"{target.story_id}#{target_pos}"


def _superseded_referrers(session: Session, project_id: ProjectId, ref: str) -> list[str]:
    """Критерии проекта, снятые с заменой на ``ref`` (``<story_id>#<position>``)."""
    rows = session.execute(
        select(UserStoryModel.story_id, StoryAcceptanceModel.position)
        .join(UserStoryModel, UserStoryModel.row_id == StoryAcceptanceModel.story_id)
        .where(
            UserStoryModel.project_id == project_id,
            StoryAcceptanceModel.superseded_by == ref,
        )
        .order_by(UserStoryModel.story_id, StoryAcceptanceModel.position)
    ).all()
    return [f"{sid}#{pos}" for sid, pos in rows]


def set_criterion_superseded(
    session: Session,
    *,
    project_id: ProjectId,
    story_id: str,
    position: int,
    superseded_by: str | None,
    author: str,
    reason: str | None = None,
) -> StoryAcceptance:
    """Снять критерий с заменой (DEBT-022) или вернуть его в силу (``superseded_by=None``).

    Снятый критерий остаётся в истории как след решения, но не входит в
    знаменатель ``coverage`` и не держит историю вне ``ready_for_review``; отметка
    ``met`` не трогается. Адрес замены проверяется на существование
    (``StoryNotFoundError`` / ``AcceptanceNotFoundError``). Та же замена
    повторно — no-op без ревизии.
    """
    model = _require_story(session, story_id, project_id=project_id)
    ac_model = _require_criterion(session, model.row_id, story_id, position)
    new = (
        None
        if superseded_by is None
        else _validate_replacement(
            session, project_id=project_id, story_id=story_id, position=position, ref=superseded_by
        )
    )
    old = ac_model.superseded_by
    if old == new:
        return StoryAcceptanceRepository(session)._to_domain(ac_model)

    ac_model.superseded_by = new
    model.last_updated = datetime.now(UTC)
    session.flush()

    rev.write(
        session,
        project_id=model.project_id,
        entity_kind=EntityKind.STORY,
        entity_id=model.row_id,
        author=author,
        diff=_diff("criterion_superseded", position=position, old=old, new=new),
        reason=reason,
    )
    activity_service.emit_for_write(
        session,
        model.project_id,
        "story.criterion_superseded" if new else "story.criterion_reinstated",
        author,
        scope_kind="story",
        scope_id=story_id,
        payload={"position": position, "superseded_by": new, "old_superseded_by": old},
        summary=(
            f"Story {story_id}: criterion {position} superseded by {new}"
            if new
            else f"Story {story_id}: criterion {position} back in force"
        ),
    )
    return StoryAcceptanceRepository(session)._to_domain(ac_model)


def set_criterion_met(
    session: Session,
    *,
    project_id: ProjectId,
    story_id: str,
    position: int,
    met: bool,
    author: str,
    reason: str | None = None,
) -> StoryAcceptance:
    model = _require_story(session, story_id, project_id=project_id)
    ac_model = _require_criterion(session, model.row_id, story_id, position)

    if bool(ac_model.met) == met:
        # Idempotent — return without writing a revision.
        return StoryAcceptanceRepository(session)._to_domain(ac_model)

    old_met = bool(ac_model.met)
    ac_model.met = met
    model.last_updated = datetime.now(UTC)
    session.flush()

    rev.write(
        session,
        project_id=model.project_id,
        entity_kind=EntityKind.STORY,
        entity_id=model.row_id,
        author=author,
        diff=_diff("criterion_met", position=position, old=old_met, new=met),
        reason=reason,
    )
    activity_service.emit_for_write(
        session,
        model.project_id,
        "story.criterion_met",
        author,
        scope_kind="story",
        scope_id=story_id,
        payload={"position": position, "met": met, "old_met": old_met},
        summary=f"Story {story_id}: criterion {position} met={met}",
    )
    search_service.index_story(session, model)
    return StoryAcceptanceRepository(session)._to_domain(ac_model)
