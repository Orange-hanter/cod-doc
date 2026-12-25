"""User story / acceptance / link / section repositories."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from cod_doc.domain.entities import (
    Priority,
    StoryAcceptance,
    StoryLink,
    StoryLinkKind,
    StoryRelation,
    StorySection,
    UserStory,
    UserStoryStatus,
)
from cod_doc.infra import ordering
from cod_doc.infra.models import (
    StoryAcceptanceModel,
    StoryLinkModel,
    StorySectionModel,
    UserStoryModel,
)
from cod_doc.infra.repositories.base import BaseRepository, require_int_project_id, require_key

if TYPE_CHECKING:
    from cod_doc.domain.ids import ProjectId


class UserStoryRepository(BaseRepository[UserStory, UserStoryModel]):
    model_cls = UserStoryModel

    def _to_domain(self, model: UserStoryModel) -> UserStory:
        return UserStory(
            row_id=model.row_id,
            project_id=model.project_id,
            story_id=model.story_id,
            narrative=model.narrative,
            status=UserStoryStatus(model.status),
            priority=Priority(model.priority),
            created=model.created,
            last_updated=model.last_updated,
            section_id=model.section_id,
        )

    def _to_model(self, entity: UserStory) -> UserStoryModel:
        kwargs: dict[str, Any] = {
            "project_id": entity.project_id,
            "story_id": entity.story_id,
            "narrative": entity.narrative,
            "status": entity.status.value,
            "priority": entity.priority.value,
        }
        if entity.row_id is not None:
            kwargs["row_id"] = entity.row_id
        if entity.created is not None:
            kwargs["created"] = entity.created
        if entity.last_updated is not None:
            kwargs["last_updated"] = entity.last_updated
        if entity.section_id is not None:
            kwargs["section_id"] = entity.section_id
        return UserStoryModel(**kwargs)

    def get_by_story_id(self, story_id: str, *, project_id: ProjectId) -> UserStory | None:
        # STO-023: story_id уникален в проекте (0047), не во всей БД.
        require_int_project_id(project_id)
        require_key(story_id, "story_id")
        stmt = select(UserStoryModel).where(
            UserStoryModel.project_id == project_id, UserStoryModel.story_id == story_id
        )
        m = self.session.execute(stmt).scalar_one_or_none()
        return self._to_domain(m) if m else None

    def list_for_project(self, project_id: ProjectId) -> list[UserStory]:
        stmt = (
            select(UserStoryModel)
            .where(UserStoryModel.project_id == project_id)
            .order_by(UserStoryModel.story_id)
        )
        return [self._to_domain(m) for m in self.session.execute(stmt).scalars()]


class StoryAcceptanceRepository(BaseRepository[StoryAcceptance, StoryAcceptanceModel]):
    model_cls = StoryAcceptanceModel

    def _to_domain(self, model: StoryAcceptanceModel) -> StoryAcceptance:
        return StoryAcceptance(
            row_id=model.row_id,
            story_id=model.story_id,
            position=model.position,
            rank=model.rank,
            criterion=model.criterion,
            met=bool(model.met),
            superseded_by=model.superseded_by,
        )

    def _to_model(self, entity: StoryAcceptance) -> StoryAcceptanceModel:
        kwargs: dict[str, Any] = {
            "story_id": entity.story_id,
            "position": entity.position,
            "rank": entity.rank,
            "criterion": entity.criterion,
            "met": entity.met,
            "superseded_by": entity.superseded_by,
        }
        if entity.row_id is not None:
            kwargs["row_id"] = entity.row_id
        return StoryAcceptanceModel(**kwargs)

    def list_for_story(self, story_id: int) -> list[StoryAcceptance]:
        stmt = (
            select(StoryAcceptanceModel)
            .where(StoryAcceptanceModel.story_id == story_id)
            .order_by(*ordering.order_by(StoryAcceptanceModel))
        )
        return [self._to_domain(m) for m in self.session.execute(stmt).scalars()]


class StoryLinkRepository(BaseRepository[StoryLink, StoryLinkModel]):
    model_cls = StoryLinkModel

    def _to_domain(self, model: StoryLinkModel) -> StoryLink:
        return StoryLink(
            row_id=model.row_id,
            story_id=model.story_id,
            to_kind=StoryLinkKind(model.to_kind),
            to_ref=model.to_ref,
            relation=StoryRelation(model.relation),
        )

    def _to_model(self, entity: StoryLink) -> StoryLinkModel:
        kwargs: dict[str, Any] = {
            "story_id": entity.story_id,
            "to_kind": entity.to_kind.value,
            "to_ref": entity.to_ref,
            "relation": entity.relation.value,
        }
        if entity.row_id is not None:
            kwargs["row_id"] = entity.row_id
        return StoryLinkModel(**kwargs)

    def list_for_story(self, story_id: int) -> list[StoryLink]:
        stmt = (
            select(StoryLinkModel)
            .where(StoryLinkModel.story_id == story_id)
            .order_by(StoryLinkModel.row_id)
        )
        return [self._to_domain(m) for m in self.session.execute(stmt).scalars()]


class StorySectionRepository(BaseRepository[StorySection, StorySectionModel]):
    model_cls = StorySectionModel

    def _to_domain(self, model: StorySectionModel) -> StorySection:
        return StorySection(
            row_id=model.row_id,
            project_id=model.project_id,
            key=model.key,
            title=model.title,
            position=model.position,
            rank=model.rank,
            responsibility=model.responsibility,
            out_of_scope=model.out_of_scope,
            spec_doc_id=model.spec_doc_id,
            spec_doc_key=model.spec_doc.doc_key if model.spec_doc else None,
        )

    def _to_model(self, entity: StorySection) -> StorySectionModel:
        kwargs: dict[str, Any] = {
            "project_id": entity.project_id,
            "key": entity.key,
            "title": entity.title,
            "position": entity.position,
            "rank": entity.rank,
            "responsibility": entity.responsibility,
            "out_of_scope": entity.out_of_scope,
            "spec_doc_id": entity.spec_doc_id,
        }
        if entity.row_id is not None:
            kwargs["row_id"] = entity.row_id
        return StorySectionModel(**kwargs)

    def get_by_key(self, project_id: ProjectId, key: str) -> StorySection | None:
        # key уникален в проекте (uq_story_section_project_key): с
        # project_id=None или key=None запрос тихо вернул бы «не найдено».
        require_int_project_id(project_id)
        require_key(key, "key")
        stmt = select(StorySectionModel).where(
            StorySectionModel.project_id == project_id,
            StorySectionModel.key == key,
        )
        m = self.session.execute(stmt).scalar_one_or_none()
        return self._to_domain(m) if m else None

    def list_for_project(self, project_id: ProjectId) -> list[StorySection]:
        """Секции в порядке показа — по рангу (CLO-004, ``ordering.order_by``)."""
        stmt = (
            select(StorySectionModel)
            .where(StorySectionModel.project_id == project_id)
            .order_by(*ordering.order_by(StorySectionModel))
        )
        return [self._to_domain(m) for m in self.session.execute(stmt).scalars()]

    def next_position(self, project_id: ProjectId) -> int:
        """Следующая позиция в конце списка.

        ADO-161. Считается агрегатом, а не выгрузкой всех секций проекта:
        читать N строк и их поля ради одного максимума — лишняя работа
        ровно на каждой ``create_section``.

        С CLO-004 это только advisory-число: порядок держит ранг, который
        ``create_section`` ставит отдельно (``ordering.insert_rank``).
        Два параллельных создания с одним номером — дублирующийся
        ``position``, а не ошибка: порядок между ними решают ранг и ``uid``.
        """
        stmt = select(func.max(StorySectionModel.position)).where(
            StorySectionModel.project_id == project_id
        )
        return (self.session.execute(stmt).scalar() or 0) + 1
