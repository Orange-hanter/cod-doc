"""Какой документ можно отдать модели: ``llm-ignore`` и метка доступа (RFC 37 §15.4).

Один ответ для ассистента, куратора, проверки разделов и описи на странице историй.
Модуль ниже ``assist_service``: его зовут и те, кто об ассистенте не знает.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Literal

from sqlalchemy import select

from cod_doc.domain.entities import Sensitivity
from cod_doc.infra.models import DocumentModel, ProjectModel
from cod_doc.services import llm_privacy, project_root

if TYPE_CHECKING:
    from collections.abc import Collection

    from sqlalchemy.orm import Session

    from cod_doc.config import Config
    from cod_doc.domain.ids import ProjectId

__all__ = ["OPEN_SENSITIVITIES", "DocRefusal", "closed_keys", "policy_for", "refusal"]

#: Метки, с которыми документ можно отдать модели; незнакомая — закрыта, как restricted.
#: Перечень, а не «все, кроме restricted»: новая метка закрыта, пока её сюда не впишут.
OPEN_SENSITIVITIES: Final = frozenset(
    {Sensitivity.PUBLIC, Sensitivity.INTERNAL, Sensitivity.CONFIDENTIAL}
)

DocRefusal = Literal["llm-ignore", "restricted"]


def policy_for(session: Session, project_id: ProjectId, cfg: Config) -> llm_privacy.PrivacyPolicy:
    """``llm-ignore`` проекта (файл в корне + ``cfg.privacy.ignore[slug]``) и маски узла."""
    slug = session.scalar(select(ProjectModel.slug).where(ProjectModel.row_id == project_id))
    return llm_privacy.load_policy(
        # Тот же корень, из которого ассистент читает код: иначе файл правил не найден (DEBT-094).
        project_root.of(session, project_id),
        extra_ignore=cfg.privacy.ignore.get(slug or "", ()),
        extra_mask=cfg.privacy.mask,
    )


def refusal(
    doc_key: str, sensitivity: Sensitivity, policy: llm_privacy.PrivacyPolicy | None
) -> DocRefusal | None:
    """Почему документ не идёт модели. Без ``policy`` метка доступа всё равно действует."""
    if policy is not None and llm_privacy.is_ignored(policy, f"document:{doc_key}"):
        return "llm-ignore"
    return None if sensitivity in OPEN_SENSITIVITIES else "restricted"


def closed_keys(
    session: Session,
    project_id: ProjectId,
    keys: Collection[str],
    policy: llm_privacy.PrivacyPolicy | None,
) -> set[str]:
    """Ключи из списка, которые читать нельзя. Документ, удалённый из БД, тоже закрыт:
    он мог остаться в индексе поиска, и его метку не установить."""
    rows = session.execute(
        select(DocumentModel.doc_key, DocumentModel.sensitivity).where(
            DocumentModel.project_id == project_id, DocumentModel.doc_key.in_(keys)
        )
    )
    opened = {key for key, label in rows if refusal(key, label, policy) is None}
    return set(keys) - opened
