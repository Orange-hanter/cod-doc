"""Plan and PlanSection repositories."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from cod_doc.domain.entities import Plan, PlanSection
from cod_doc.infra import ordering
from cod_doc.infra.models import PlanModel, PlanSectionModel
from cod_doc.infra.repositories.base import BaseRepository, require_int_project_id, require_key

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cod_doc.domain.ids import ProjectId


class PlanRepository(BaseRepository[Plan, PlanModel]):
    model_cls = PlanModel

    def _to_domain(self, model: PlanModel) -> Plan:
        return Plan(
            row_id=model.row_id,
            project_id=model.project_id,
            scope=model.scope,
            principle=model.principle,
            module_id=model.module_id,
            parent_doc_id=model.parent_doc_id,
            completed_log_id=model.completed_log_id,
            created=model.created,
            last_updated=model.last_updated,
            id_prefix=model.id_prefix,
            rank=model.rank,
        )

    def _to_model(self, entity: Plan) -> PlanModel:
        kwargs: dict[str, Any] = {
            "project_id": entity.project_id,
            "scope": entity.scope,
            "principle": entity.principle,
            "module_id": entity.module_id,
            "parent_doc_id": entity.parent_doc_id,
            "completed_log_id": entity.completed_log_id,
            "id_prefix": entity.id_prefix,
        }
        if entity.row_id is not None:
            kwargs["row_id"] = entity.row_id
        if entity.created is not None:
            kwargs["created"] = entity.created
        if entity.last_updated is not None:
            kwargs["last_updated"] = entity.last_updated
        return PlanModel(**kwargs)

    def get_by_scope(self, scope: str, *, project_id: ProjectId) -> Plan | None:
        # STO-023: scope уникален в проекте (0047), без project_id hub-БД с
        # одинаковым scope в двух проектах дала бы MultipleResultsFound.
        require_int_project_id(project_id)
        require_key(scope, "scope")
        stmt = select(PlanModel).where(PlanModel.project_id == project_id, PlanModel.scope == scope)
        model = self.session.execute(stmt).scalar_one_or_none()
        return self._to_domain(model) if model else None

    def section_count_in_scopes(self, scopes: Sequence[str], project_id: ProjectId) -> int:
        """Сколько секций у планов проекта с одним из ``scopes`` — для «отпечатка» гонки."""
        return int(
            self.session.execute(
                select(func.count(PlanSectionModel.row_id))
                .join(PlanModel, PlanModel.row_id == PlanSectionModel.plan_id)
                .where(PlanModel.scope.in_(list(scopes)), PlanModel.project_id == project_id)
            ).scalar_one()
        )


class PlanSectionRepository(BaseRepository[PlanSection, PlanSectionModel]):
    model_cls = PlanSectionModel

    def _to_domain(self, model: PlanSectionModel) -> PlanSection:
        return PlanSection(
            row_id=model.row_id,
            plan_id=model.plan_id,
            letter=model.letter,
            title=model.title,
            slug=model.slug,
            position=model.position,
            rank=model.rank,
            doc_id=model.doc_id,
            module_id=model.module_id,
        )

    def _to_model(self, entity: PlanSection) -> PlanSectionModel:
        kwargs: dict[str, Any] = {
            "plan_id": entity.plan_id,
            "letter": entity.letter,
            "title": entity.title,
            "slug": entity.slug,
            "position": entity.position,
            "rank": entity.rank,
            "doc_id": entity.doc_id,
            "module_id": entity.module_id,
        }
        if entity.row_id is not None:
            kwargs["row_id"] = entity.row_id
        return PlanSectionModel(**kwargs)

    def list_for_plan(self, plan_id: int) -> list[PlanSection]:
        stmt = (
            select(PlanSectionModel)
            .where(PlanSectionModel.plan_id == plan_id)
            .order_by(*ordering.order_by(PlanSectionModel))
        )
        return [self._to_domain(m) for m in self.session.execute(stmt).scalars()]
