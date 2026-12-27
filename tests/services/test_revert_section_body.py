"""Откат ревизии секции не теряет текст вне diff'а.

Diff ревизии хранит три строки контекста. Прежний откат собирал из него «старое
тело» целиком и записывал обрывок: 2026-12-15 так усеклись 14 секций orakul.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime

import pytest

from cod_doc.domain.entities import DocumentStatus, DocumentType, EntityKind, saved_row_id
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ProjectModel
from cod_doc.services import doc_service, revert_service, revision_service
from cod_doc.services.doc_service import _unified_diff
from cod_doc.services.revert_service import restore_section_body
from cod_doc.services.revision_service import RevertNotSupportedError

LONG = "\n".join(f"строка {i}" for i in range(40))


def _diff(old: str, new: str) -> str:
    return _unified_diff(old, new, label="section:d#a")


@pytest.mark.parametrize(
    ("old", "new"),
    [
        (LONG, LONG.replace("строка 20", "правка")),
        (LONG, LONG.replace("строка 39", "хвост")),  # последняя строка без \n
        (LONG, LONG.replace("строка 2\n", "A\n").replace("строка 30", "B")),  # два ханка
        (LONG, LONG + "\n"),
        (LONG + "\n", LONG),
        (LONG, ""),
        ("", LONG),
        ("a", "b"),
        ("a+b", "a+b+c\n+d"),
        ("---\nx", "---\ny"),
        ("@@ -1 +1 @@\nx", "@@ -1 +1 @@\ny"),
    ],
)
def test_round_trip(old: str, new: str) -> None:
    assert restore_section_body(new, _diff(old, new)) == old


def test_round_trip_on_random_edits() -> None:
    rng = random.Random(7)
    alphabet = ["a", "b", "+a", "-b", " a", "", "@@ -1 +1 @@", "---", "+++ section:x#y"]
    for _ in range(3000):
        old_lines = [rng.choice(alphabet) for _ in range(rng.randint(0, 14))]
        new_lines = list(old_lines)
        for _ in range(rng.randint(1, 3)):
            at = rng.randint(0, len(new_lines))
            new_lines[at : at + rng.randint(0, 2)] = [
                rng.choice(alphabet) for _ in range(rng.randint(0, 2))
            ]
        old = "\n".join(old_lines) + rng.choice(["", "\n"])
        new = "\n".join(new_lines) + rng.choice(["", "\n"])
        if old != new:
            assert restore_section_body(new, _diff(old, new)) == old, (old, new)


def test_later_edit_elsewhere_survives() -> None:
    new = LONG.replace("строка 20", "правка")
    later = "вставлено\n" + new
    assert restore_section_body(later, _diff(LONG, new)) == "вставлено\n" + LONG


def test_later_edit_of_same_lines_is_refused() -> None:
    new = LONG.replace("строка 20", "правка")
    later = new.replace("правка", "ещё правка")
    assert restore_section_body(later, _diff(LONG, new)) is None


def test_ambiguous_place_is_refused() -> None:
    new = LONG.replace("строка 20", "правка")
    assert restore_section_body(f"x\n{new}\n{new}\n", _diff(LONG, new)) is None


def test_revert_keeps_whole_section(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        now = datetime.now(UTC)
        project = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
        project.created = project.updated = now
        session.add(project)
        session.flush()
        pid = project.row_id
        doc = doc_service.create(
            session,
            project_id=pid,
            doc_key="d",
            path="d.md",
            type=DocumentType.GUIDE,
            status=DocumentStatus.DRAFT,
            title="D",
            author="human:t",
        )
        doc_service.add_section(
            session,
            project_id=pid,
            document_id=saved_row_id(doc),
            anchor="a",
            heading="A",
            level=2,
            position=0,
            body=LONG,
            author="human:t",
        )

        def patch(body: str) -> str:
            section = doc_service.patch_section(
                session,
                project_id=pid,
                document_id=saved_row_id(doc),
                anchor="a",
                new_body=body,
                author="human:t",
            )
            head = revision_service.head_for_entity(
                session, EntityKind.SECTION, saved_row_id(section), project_id=pid
            )
            assert head is not None
            return head

        def body() -> str:
            return doc_service.get_sections(session, saved_row_id(doc), project_id=pid)[0].body

        first = patch(LONG.replace("строка 20", "правка"))
        revert_service.revert(session, first, author="human:t", project_id=pid)
        assert body() == LONG

        second = patch(LONG.replace("строка 5\n", "X\n"))
        third = LONG.replace("строка 5\n", "Y\n")
        patch(third)
        with pytest.raises(RevertNotSupportedError, match="no longer applies"):
            revert_service.revert(session, second, author="human:t", project_id=pid)
        assert body() == third
