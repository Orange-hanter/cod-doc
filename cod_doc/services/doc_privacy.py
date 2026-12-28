"""Какой документ можно отдать модели: ``llm-ignore`` и метка доступа (RFC 37 §15.4).

Один ответ для ассистента, куратора, проверки разделов, генераторов веб-интерфейса и
эмбеддера. Модуль ниже ``assist_service``: его зовут и те, кто об ассистенте не знает.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from sqlalchemy import select

from cod_doc.domain.entities import Sensitivity
from cod_doc.infra.models import DocumentModel, ProjectModel
from cod_doc.services import import_service, llm_privacy, markdown_parse, project_root

if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from sqlalchemy.orm import Session

    from cod_doc.config import Config
    from cod_doc.domain.entities import Document
    from cod_doc.domain.ids import ProjectId

__all__ = [
    "OPEN_SENSITIVITIES",
    "DocRefusal",
    "closed_keys",
    "doc_gate",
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


def _key_refusal(
    doc_key: str, sensitivity: Sensitivity, policy: llm_privacy.PrivacyPolicy | None
) -> DocRefusal | None:
    """Правило ``doc:<ключ>`` и метка — всё, что известно о документе без его файла."""
    if policy is not None and llm_privacy.is_ignored(policy, f"document:{doc_key}"):
        return "llm-ignore"
    return None if sensitivity in OPEN_SENSITIVITIES else "restricted"


def _names(root: Path, file: Path) -> list[str] | None:
    """Пути файла от корня: свой и конца символьной ссылки; ``None`` — файл вне корня."""
    target = file.resolve()
    if not (file.is_relative_to(root) and target.is_relative_to(root)):
        return None
    return sorted({p.relative_to(root).as_posix() for p in (file, target)})


def _source_names(root: Path | None, doc_key: str, path: str) -> list[str]:
    """Пути файлов от корня, текст которых может нести документ; без пути — ни одного.

    Прежние импорты заводили на файл два документа, с ``docs/`` в ключе и без. Когда файла
    по своему пути нет, документ мог прийти из файла по ключу — как в
    ``import_service.ProjectFiles.candidates``.
    """
    if not path:
        return []
    if root is not None and (root / path).is_file():
        return [path]
    return [path, f"{doc_key}.md", f"docs/{doc_key}.md"]


def _real_files(root: Path | None, doc_key: str, path: str) -> set[Path]:
    """``_source_names`` на диске: символьные ссылки пройдены до конца."""
    names = _source_names(root, doc_key, path)
    return {(root / n).resolve() if root is not None else Path(n) for n in names}


def _closed_files(
    session: Session,
    project_id: ProjectId,
    root: Path | None,
    policy: llm_privacy.PrivacyPolicy | None,
) -> dict[Path, DocRefusal]:
    """Файлы документов, закрытых меткой или правилом ``doc:``, — для второго документа на файл.

    Читаются три колонки и только у закрытых меткой; у всех — лишь когда в политике есть
    правила ``doc:``: по ним документ в запросе не отобрать.
    """
    query = select(DocumentModel.doc_key, DocumentModel.path, DocumentModel.sensitivity).where(
        DocumentModel.project_id == project_id
    )
    if policy is None or not policy.has_doc_rules:
        query = query.where(DocumentModel.sensitivity.not_in(OPEN_SENSITIVITIES))
    closed: dict[Path, DocRefusal] = {}
    for key, path, label in session.execute(query):
        if why := _key_refusal(key, label, policy):
            closed.update(dict.fromkeys(_real_files(root, key, path), why))
    return closed


def doc_gate(
    session: Session, project_id: ProjectId, policy: llm_privacy.PrivacyPolicy | None
) -> Callable[[DocumentModel | Document], DocRefusal | None]:
    """Проверка документов проекта: почему текст документа из базы не идёт ни модели, ни эмбеддеру.

    Закрывают метка доступа, правило на ключ (``doc:…``), правило на путь файла или на конец
    символьной ссылки и другой закрытый документ на том же файле: такой файл не читается с
    диска (``file_gate``), и тот же текст из базы его не обходит. Метка берётся из базы, а не
    из файла: отправляется текст базы. Без ``policy`` метка всё равно действует.
    """
    found = project_root.of(session, project_id)
    root = found.resolve() if found is not None else None
    closed: dict[Path, DocRefusal] | None = None

    def _path_closed(path: str) -> bool:
        if policy is None:
            return False
        names = [path] if root is None else _names(root, root / path)
        return names is None or any(llm_privacy.is_path_ignored(policy, n) for n in names)

    def _refusal(doc: DocumentModel | Document) -> DocRefusal | None:
        nonlocal closed
        if why := _key_refusal(doc.doc_key, doc.sensitivity, policy):
            return why
        if not doc.path:
            return None  # документ без файла: правила путей к нему не относятся
        if any(_path_closed(name) for name in _source_names(root, doc.doc_key, doc.path)):
            return "llm-ignore"
        if closed is None:
            closed = _closed_files(session, project_id, root, policy)
        files = _real_files(root, doc.doc_key, doc.path) if closed else ()
        return next((closed[f] for f in files if f in closed), None)

    return _refusal


def refusal(
    session: Session, doc: DocumentModel | Document, policy: llm_privacy.PrivacyPolicy | None
) -> DocRefusal | None:
    """``doc_gate`` для одного документа; в цикле по документам бери ``doc_gate``."""
    return doc_gate(session, doc.project_id, policy)(doc)


def closed_keys(
    session: Session,
    project_id: ProjectId,
    keys: Collection[str],
    policy: llm_privacy.PrivacyPolicy | None,
) -> set[str]:
    """Ключи из списка, которые читать нельзя. Документ, удалённый из БД, тоже закрыт:
    он мог остаться в индексе поиска, и его метку не установить."""
    docs = session.scalars(
        select(DocumentModel).where(
            DocumentModel.project_id == project_id, DocumentModel.doc_key.in_(keys)
        )
    ).all()
    gate = doc_gate(session, project_id, policy)
    return set(keys) - {d.doc_key for d in docs if gate(d) is None}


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
    closed = _closed_files(session, project_id, root, policy)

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
                if why := _key_refusal(key, label, policy):
                    return why
        # Закрытый документ мог прийти по символьной ссылке на этот файл.
        if why := closed.get(file.resolve()):
            return why
        # Метка в самом файле: он не импортирован или правлен после импорта.
        return None if _frontmatter_label(file) in OPEN_SENSITIVITIES else "restricted"

    return _refusal
