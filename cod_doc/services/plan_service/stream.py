"""Потоковый план: работа без RFC, секция на продуктовый модуль (IDE-009).

Задача истории или модуля не обязана называть план: она ложится в единственный
план проекта ``stream``, в секцию, привязанную к модулю (``plan_section.module_id``).
Эта привязка — единственная связь задачи с модулем.

Одна секция на модуль держится здесь, а не индексом: две реплики могут завести её
независимо, и после pull их две. Поэтому ``ensure_module_section`` берёт первую по
порядку, а ``remove_module_sections`` обходит все.

Caller owns the transaction.
"""

from __future__ import annotations

from itertools import chain, product
from string import ascii_uppercase
from typing import TYPE_CHECKING

from sqlalchemy import func, select

from cod_doc.infra import ordering
from cod_doc.infra.models import PlanSectionModel, StorySectionModel, TaskModel
from cod_doc.infra.repositories import PlanRepository, PlanSectionRepository

from ._types import ModuleHasTasksError, UnknownModuleError
from .sections import create_plan, create_section, delete_section

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.entities import Plan, PlanSection
    from cod_doc.domain.ids import ProjectId

STREAM_SCOPE = "stream"
STREAM_PRINCIPLE = "stream: работы без RFC"
STREAM_ID_PREFIX = "WRK"


def require_module(session: Session, project_id: ProjectId, key: str) -> StorySectionModel:
    """Модуль проекта по ключу; иначе ``UnknownModuleError``."""
    model = session.scalars(
        select(StorySectionModel).where(
            StorySectionModel.project_id == project_id, StorySectionModel.key == key
        )
    ).one_or_none()
    if model is None:
        raise UnknownModuleError(key)
    return model


def ensure_stream_plan(session: Session, *, project_id: ProjectId, author: str) -> Plan:
    """План ``stream`` проекта; заведённый пользователем берётся как есть."""
    plan = PlanRepository(session).get_by_scope(STREAM_SCOPE, project_id=project_id)
    return plan or create_plan(
        session,
        project_id=project_id,
        scope=STREAM_SCOPE,
        principle=STREAM_PRINCIPLE,
        id_prefix=STREAM_ID_PREFIX,
        author=author,
    )


def ensure_module_section(
    session: Session, *, project_id: ProjectId, module_key: str, author: str
) -> PlanSection:
    """Секция модуля в потоковом плане; нет плана или секции — завести."""
    module = require_module(session, project_id, module_key)
    repo = PlanSectionRepository(session)
    if bound := _bound_sections(session, module):
        section = repo.get(bound[0].row_id)
        assert section is not None
        return section
    plan = ensure_stream_plan(session, project_id=project_id, author=author)
    assert plan.row_id is not None
    used = {s.letter.upper() for s in repo.list_for_plan(plan.row_id)}
    letters = chain(ascii_uppercase, map("".join, product(ascii_uppercase, repeat=2)))
    return create_section(
        session,
        project_id=project_id,
        plan_scope=STREAM_SCOPE,
        letter=next(letter for letter in letters if letter not in used),
        title=module.title,
        module=module,
        author=author,
    )


def remove_module_sections(
    session: Session,
    *,
    project_id: ProjectId,
    module_key: str,
    author: str,
    reason: str,
    into: str | None = None,
) -> None:
    """Удалить секцию модуля; задачи — в секцию модуля ``into``.

    Без ``into`` модуль с задачами — ``ModuleHasTasksError`` с их числом.
    """
    sections = _bound_sections(session, require_module(session, project_id, module_key))
    ids = [s.row_id for s in sections]
    tasks = session.scalar(
        select(func.count()).select_from(TaskModel).where(TaskModel.section_id.in_(ids))
    )
    target: str | None = None
    if tasks:
        if into is None:
            raise ModuleHasTasksError(module_key, tasks)
        target = ensure_module_section(
            session, project_id=project_id, module_key=into, author=author
        ).letter
    for section in sections:
        delete_section(
            session,
            project_id=project_id,
            plan_scope=STREAM_SCOPE,
            letter=section.letter,
            reassign_to=target,
            author=author,
            reason=reason,
        )


def _bound_sections(session: Session, module: StorySectionModel) -> list[PlanSectionModel]:
    return list(
        session.scalars(
            select(PlanSectionModel)
            .where(PlanSectionModel.module_id == module.row_id)
            .order_by(*ordering.order_by(PlanSectionModel))
        )
    )
