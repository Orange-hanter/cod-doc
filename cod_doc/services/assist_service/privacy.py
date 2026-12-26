"""Политика приватности хода ассистента (RFC 37 §15.4): одна сборка на все вызовы."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.infra.models import ProjectModel
from cod_doc.services import llm_privacy

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.config import Config
    from cod_doc.domain.ids import ProjectId

__all__ = ["policy_for"]


def policy_for(session: Session, project_id: ProjectId, cfg: Config) -> llm_privacy.PrivacyPolicy:
    """``llm-ignore`` проекта (файл в корне + ``cfg.privacy.ignore[slug]``) и маски узла."""
    row = session.execute(
        select(ProjectModel.slug, ProjectModel.root_path).where(ProjectModel.row_id == project_id)
    ).one_or_none()
    slug, root = (row[0], row[1]) if row is not None else ("", None)
    return llm_privacy.load_policy(
        Path(root) if root else None,
        extra_ignore=cfg.privacy.ignore.get(slug, ()),
        extra_mask=cfg.privacy.mask,
    )
