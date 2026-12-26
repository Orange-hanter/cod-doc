"""Файл отставшей копии: содержит прежний текст документа, а не новую правку (DEBT-045).

``detect_drift`` называет ``edited_in_place`` любой файл, который разошёлся с
неизменной БД. Так же выглядит файл из копии репозитория, отставшей от БД: его
хэш не совпадает с последней выгрузкой, хотя никто его не правил. Импорт такого
файла возвращает в БД старый текст поверх нового.

Хэши прежних выгрузок не хранятся, зато хранится история: ревизии секций —
обратимые diff'ы, ревизии документа несут прежние значения полей. Место файла,
равное прошлому значению и не равное текущему, — признак отставшей копии.
Достаточно одного: файл, где рядом есть и новая правка, тоже вернул бы старое.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.domain.entities import EntityKind
from cod_doc.infra.models import DocumentModel, RevisionModel, SectionModel
from cod_doc.services.markdown_parse import parse_markdown
from cod_doc.services.revert_service import restore_section_body

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.markdown_parse import ParsedMarkdown

__all__ = ["outdated_parts"]

#: Поля документа, которые импорт берёт из frontmatter, и ключ ревизии ``op=status``.
_FRONTMATTER_FIELDS = ("type", "status", "owner", "sensitivity")


def _diffs(
    session: Session, project_id: ProjectId, kind: EntityKind, entity_id: int
) -> Iterator[str]:
    """Diff'ы ревизий сущности, новые первыми."""
    yield from session.execute(
        select(RevisionModel.diff)
        .where(
            RevisionModel.project_id == project_id,
            RevisionModel.entity_kind == kind.value,
            RevisionModel.entity_id == entity_id,
        )
        .order_by(RevisionModel.row_id.desc())
    ).scalars()


def _had_body(session: Session, project_id: ProjectId, section: SectionModel, text: str) -> bool:
    """Было ли у секции раньше тело ``text``."""
    body = section.body
    for diff in _diffs(session, project_id, EntityKind.SECTION, section.row_id):
        if diff.startswith("--- /dev/null"):
            return False  # создание секции: раньше тела не было
        previous = restore_section_body(body, diff)
        if previous is None:
            return False  # история не читается дальше этого места
        if previous.strip("\n") == text:
            return True
        body = previous
    return False


def _outdated_fields(
    session: Session, project_id: ProjectId, doc: DocumentModel, parsed: ParsedMarkdown
) -> list[str]:
    """Секции и поля файла, которых в документе больше нет, — по ревизиям документа."""
    in_file: dict[str, str] = {"preamble": parsed.preamble}
    if parsed.title_h1 is not None:
        in_file["title"] = parsed.title_h1
    for field in _FRONTMATTER_FIELDS:
        if (value := parsed.frontmatter.get(field)) is not None:
            in_file[field] = str(value)
    changed = {
        field: value
        for field, value in in_file.items()
        if value.strip() != str(getattr(doc, field) or "").strip()
    }
    bodies = {s.anchor: s.body for s in parsed.sections}
    current = set(
        session.execute(
            select(SectionModel.anchor).where(SectionModel.document_id == doc.row_id)
        ).scalars()
    )
    gone = {anchor: body for anchor, body in bodies.items() if anchor not in current}
    if not changed and not gone:
        return []

    found: list[str] = []
    for diff in _diffs(session, project_id, EntityKind.DOCUMENT, doc.row_id):
        if not diff.startswith("{"):
            continue  # создание документа: unified diff преамбулы
        entry = json.loads(diff)
        match entry.get("op"):
            case "metadata":
                before = {f: c["from"] for f, c in entry["changes"].items()}
            case "status":
                before = {"status": entry["from"]}
            case "delete_section":
                before = {}
                removed = restore_section_body("", entry["diff"])
                body = gone.get(entry["anchor"])
                if body is not None and body == (removed or "").strip("\n"):
                    found.append(f"#{entry['anchor']}")
            case "rename_section":
                before = {}
                if entry["from"]["anchor"] in gone:
                    found.append(f"#{entry['from']['anchor']}")
            case _:
                continue
        found += [
            field
            for field, value in before.items()
            if field in changed and str(value or "").strip() == changed[field].strip()
        ]
    return found


def outdated_parts(
    session: Session, *, project_id: ProjectId, document_id: int, file_text: str
) -> list[str]:
    """Места файла с прежним содержимым: ``#anchor`` секций и имена полей документа.

    Пустой список — в файле нет ничего, что БД уже заменила: его правил человек.
    """
    doc = session.get(DocumentModel, document_id)
    if doc is None or doc.project_id != project_id:
        raise LookupError(f"document #{document_id} not found in project #{project_id}")
    parsed = parse_markdown(file_text)
    in_file = {s.anchor: s.body for s in parsed.sections}
    sections = session.execute(
        select(SectionModel).where(
            SectionModel.document_id == document_id, SectionModel.anchor.in_(in_file)
        )
    ).scalars()
    parts = [
        f"#{section.anchor}"
        for section in sections
        if section.body.strip("\n") != in_file[section.anchor]
        and _had_body(session, project_id, section, in_file[section.anchor])
    ]
    parts += _outdated_fields(session, project_id, doc, parsed)
    return list(dict.fromkeys(parts))
