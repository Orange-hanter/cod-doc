"""Политика приватности хода ассистента (RFC 37 §15.4): одна сборка на все вызовы."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.infra.models import ProjectModel
from cod_doc.services import llm_privacy, project_root

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.config import Config
    from cod_doc.domain.ids import ProjectId

__all__ = ["policy_for"]


def policy_for(session: Session, project_id: ProjectId, cfg: Config) -> llm_privacy.PrivacyPolicy:
    """``llm-ignore`` проекта (файл в корне + ``cfg.privacy.ignore[slug]``) и маски узла."""
    slug = session.scalar(select(ProjectModel.slug).where(ProjectModel.row_id == project_id))
    return llm_privacy.load_policy(
        # Тот же корень, из которого ассистент читает код: иначе файл правил не найден (DEBT-094).
        project_root.of(session, project_id),
        extra_ignore=cfg.privacy.ignore.get(slug or "", ()),
        extra_mask=cfg.privacy.mask,
    )
