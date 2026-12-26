"""WUI-026: счётчики вкладок раздела «Решения» — по одному COUNT на вкладку.

Вкладки рисуются на пяти страницах (вопросы, ADR, граф, полки, предложения),
и каждая показывает числа всех соседей. Списки целиком ради ``len`` здесь не
грузятся: у вопросов их сотни.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, select

from cod_doc.domain.entities import QuestionStatus
from cod_doc.infra.models import ADRModel, ADRTopicModel, OpenQuestionModel
from cod_doc.services import approval_service

if TYPE_CHECKING:
    from sqlalchemy import Select
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def tab_counts(session: Session, project_id: ProjectId) -> dict[str, int]:
    """``{ключ вкладки: число}``: открытые вопросы, все ADR, полки, ждущие предложения.

    У графа числа нет: это вид того же реестра, а не отдельный набор.
    """

    def count(stmt: Select[int]) -> int:
        return int(session.execute(stmt).scalar_one())

    q = OpenQuestionModel
    proposals = approval_service.list_approvals(
        session,
        project_id,
        status=approval_service.PENDING,
        approval_type=approval_service.DOC_PATCH,
        limit=1,
    )
    return {
        "questions": count(
            select(func.count()).where(
                q.project_id == project_id, q.status == QuestionStatus.OPEN.value
            )
        ),
        "adr": count(select(func.count()).where(ADRModel.project_id == project_id)),
        "adr_shelves": count(select(func.count()).where(ADRTopicModel.project_id == project_id)),
        "proposals": int(proposals["total"]),
    }
