"""Поиск роли по имени — лист без зависимостей от сервисов.

Вынесен из ``persona_service``, чтобы ``story_service.personas`` резолвил имена,
не импортируя ``persona_service``: тот сам зовёт ``set_personas`` при слиянии
ролей, и импорт в обе стороны дал бы кольцо (SVC-006).
"""

from __future__ import annotations

import difflib
from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.infra.models import PersonaModel

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def fold(name: str) -> str:
    return name.strip().casefold()


def names_of(persona: PersonaModel) -> list[str]:
    return [persona.key, persona.title, *persona.aliases]


def all_for_project(session: Session, project_id: ProjectId) -> list[PersonaModel]:
    return list(session.scalars(select(PersonaModel).where(PersonaModel.project_id == project_id)))


def resolve(session: Session, project_id: ProjectId, name: str) -> PersonaModel | None:
    """Роль по ключу, названию или алиасу без регистра; ``None`` — такой нет."""
    folded = fold(name)
    if not folded:
        return None
    for persona in all_for_project(session, project_id):
        if folded in {fold(n) for n in names_of(persona)}:
            return persona
    return None


def suggest(session: Session, project_id: ProjectId, name: str, limit: int = 3) -> list[str]:
    """Ближайшие написания справочника (ключ, название, алиас) — для «неизвестная роль»."""
    by_fold = {fold(n): n for p in all_for_project(session, project_id) for n in names_of(p)}
    hits = difflib.get_close_matches(fold(name), list(by_fold), n=limit, cutoff=0.5)
    return [by_fold[h] for h in hits]
