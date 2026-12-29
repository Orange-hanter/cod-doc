"""Названия документов, которым импорт записал имя файла (DEBT-116).

До исправления импорт видел H1 только в первой строке тела. Заголовок после
баннера или пустой строки оставался в преамбуле, а ``title`` получал имя файла.
Повторный импорт это чинит, но требует файла и возвращает его текст поверх БД;
здесь название берётся из преамбулы самой БД.

Проекция документа при этом не меняется, поэтому дрейф не появляется: чинятся
только строки, где ``title`` в файл не выводится (``title_in_body`` — False и
нет ``title`` во frontmatter).
"""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Literal, NamedTuple

from sqlalchemy import select

from cod_doc.infra.models import DocumentModel
from cod_doc.services import doc_service
from cod_doc.services.markdown_parse import first_h1

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

__all__ = ["RestoredTitle", "SkippedTitle", "TitleRepair", "restore_titles"]

#: ``no_heading`` — в преамбуле нет H1; ``title_in_file`` — название выводится
#: в файл (или форма файла неизвестна), и правка дала бы дрейф.
type SkipReason = Literal["no_heading", "title_in_file"]


class RestoredTitle(NamedTuple):
    doc_key: str
    old: str
    new: str


class SkippedTitle(NamedTuple):
    doc_key: str
    reason: SkipReason


class TitleRepair(NamedTuple):
    restored: list[RestoredTitle]
    skipped: list[SkippedTitle]


def _named_after_file(doc: DocumentModel) -> bool:
    return doc.title in {PurePosixPath(doc.path).stem, doc.doc_key.rsplit("/", 1)[-1]}


def restore_titles(session: Session, *, project_id: ProjectId, author: str) -> TitleRepair:
    """Заменить название-имя файла на H1 из преамбулы.

    План без записи — тот же вызов с откатом транзакции: ею владеет вызывающий.
    ``last_updated`` не двигается: содержимое документа прежнее.
    """
    result = TitleRepair([], [])
    docs = session.scalars(
        select(DocumentModel)
        .where(DocumentModel.project_id == project_id)
        .order_by(DocumentModel.doc_key)
    ).all()
    for doc in filter(_named_after_file, docs):
        heading = first_h1(doc.preamble or "")
        if heading == doc.title:
            continue
        if doc.title_in_body is not False or (doc.frontmatter_json or {}).get("title"):
            # H1, снятый из тела, уже стоит в ``title``: документ так и назван.
            if heading is not None:
                result.skipped.append(SkippedTitle(doc.doc_key, "title_in_file"))
            continue
        if heading is None:
            result.skipped.append(SkippedTitle(doc.doc_key, "no_heading"))
            continue
        result.restored.append(RestoredTitle(doc.doc_key, doc.title, heading))
        doc_service.update_metadata(
            session,
            project_id=project_id,
            document_id=doc.row_id,
            author=author,
            title=heading,
            reason="restore title from heading",
            touch=False,
        )
    return result
