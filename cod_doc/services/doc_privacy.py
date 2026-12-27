"""Какой документ можно отдать модели: ``llm-ignore`` и метка доступа (RFC 37 §15.4).

Один ответ для ассистента, куратора, проверки разделов и генераторов веб-интерфейса.
Модуль ниже ``assist_service``: его зовут и те, кто об ассистенте не знает.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final, Literal

from sqlalchemy import select

from cod_doc.domain.entities import Sensitivity
from cod_doc.infra.models import DocumentModel, ProjectModel
from cod_doc.services import import_service, llm_privacy, markdown_parse, project_root

if TYPE_CHECKING:
    from collections.abc import Callable, Collection
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.config import Config
    from cod_doc.domain.ids import ProjectId

__all__ = [
    "OPEN_SENSITIVITIES",
    "DocRefusal",
    "closed_keys",
    "embed_refusal",
    "file_gate",
    "policy_for",
    "refusal",
]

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


def _names(root: Path, file: Path) -> list[str] | None:
    """Пути файла от корня: свой и конца символьной ссылки; ``None`` — файл вне корня."""
    target = file.resolve()
    if not (file.is_relative_to(root) and target.is_relative_to(root)):
        return None
    return sorted({p.relative_to(root).as_posix() for p in (file, target)})


def embed_refusal(
    session: Session, doc: DocumentModel, policy: llm_privacy.PrivacyPolicy
) -> DocRefusal | None:
    """Почему текст документа не идёт эмбеддеру: ``refusal`` и правило на путь его файла.

    Файл под таким правилом не индексируется (``file_gate``); без этой проверки тот же
    текст ушёл бы эмбеддеру запросом — из базы. Метка берётся из базы, а не из файла:
    отправляется текст базы, и правка файла до импорта к нему не относится.
    """
    if why := refusal(doc.doc_key, doc.sensitivity, policy):
        return why
    if not doc.path:
        return None  # документ без файла: правила путей к нему не относятся
    root = project_root.of(session, doc.project_id)
    names = [doc.path] if root is None else _names(root, root / doc.path)
    if names is None or any(llm_privacy.is_path_ignored(policy, n) for n in names):
        return "llm-ignore"
    return None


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


def _frontmatter_label(file: Path) -> str:
    """Метка из frontmatter файла; без метки — ``internal``, как при импорте.

    Блок, который не разобрался, но метку упоминает, читается как restricted.
    """
    try:
        parsed = markdown_parse.parse_markdown(file.read_text("utf-8-sig", errors="replace"))
    except OSError:
        return Sensitivity.RESTRICTED
    if not parsed.frontmatter and "sensitivity" in (parsed.frontmatter_raw or ""):
        return Sensitivity.RESTRICTED
    return str(parsed.frontmatter.get("sensitivity") or "").strip() or Sensitivity.INTERNAL


def file_gate(
    session: Session, project_id: ProjectId, root: Path, policy: llm_privacy.PrivacyPolicy
) -> Callable[[Path], DocRefusal | None]:
    """Проверка файла под ``root`` (путь разрешённый): почему он не идёт модели.

    Файл закрыт своим путём в ``llm-ignore``, меткой в своём frontmatter и любым закрытым
    документом, чья это проекция: иначе restricted-документ, снятый с чтения из БД,
    уходил бы текстом с диска.
    Символьная ссылка закрыта, если закрыт хотя бы один её конец или она ведёт за корень.
    """
    files = import_service.ProjectFiles(session, project_id, root)

    def _refusal(file: Path) -> DocRefusal | None:
        names = _names(root, file)
        if names is None:
            return "llm-ignore"  # вне корня правила не проверить — тот же отказ, что у is_ignored
        for name in names:
            if llm_privacy.is_path_ignored(policy, name):
                return "llm-ignore"
            # Файл ещё не импортирован — правило `doc:` сверяется с его будущим ключом.
            labels = {d.doc_key: d.sensitivity for d in files.candidates(name)} or {
                import_service.doc_key_for_path(name): Sensitivity.INTERNAL
            }
            for key, label in labels.items():
                if why := refusal(key, label, policy):
                    return why
        # Метка в самом файле: он не импортирован или правлен после импорта.
        return None if _frontmatter_label(file) in OPEN_SENSITIVITIES else "restricted"

    return _refusal
