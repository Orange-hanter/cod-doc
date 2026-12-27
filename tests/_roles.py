"""PER-015: история создаётся только с исполнителем из справочника ролей.

Тестам, которым роль не предмет проверки, нужна одна строка вместо заведения
справочника: ``acted_by=role(session, pid, "dev")``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from cod_doc.services import persona_lookup, persona_service

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def role(session: Session, project_id: ProjectId, title: str) -> list[str]:
    """``acted_by`` с ролью ``title``; роль заводится при первом обращении."""
    if persona_lookup.resolve(session, project_id, title) is None:
        n = len(persona_lookup.all_for_project(session, project_id))
        persona_service.create(
            session,
            project_id=project_id,
            key=f"role-{n + 1}",
            title=title,
            kind="human",
            author="human:test",
        )
    return [title]
