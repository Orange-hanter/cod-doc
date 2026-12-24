"""ImportService metadata sync tests."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from cod_doc.domain.entities import Project as ProjectEntity
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import DocumentModel
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import import_service

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.services.import_service import ImportReport


def _seed_project(session: Session) -> int:
    now = datetime.now(UTC)
    proj = ProjectRepository(session).add(
        ProjectEntity(slug="demo", title="Demo", root_path="/tmp/demo", config={})
    )
    proj.created = now
    proj.updated = now
    session.flush()
    assert proj.row_id is not None
    return proj.row_id


def _sha(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def test_import_or_update_syncs_existing_document_frontmatter(
    engine_with_schema,
) -> None:  # type: ignore[no-untyped-def]
    first = """---
title: Old title
type: guide
status: draft
owner: team-a
sensitivity: public
source_of_truth: false
canonical_source: docs/canonical
reviewed_on: 2026-06-05
---
# Ignored h1

Preamble v1.

## Intro

Body v1.
"""
    second = """---
title: New title
type: architecture
status: active
owner: team-b
sensitivity: confidential
source_of_truth: true
reviewed_on: 2026-06-05
---
# Ignored h1

Preamble v2.

## Intro

Body v2.
"""

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        first_report = import_service.import_or_update_markdown(
            session,
            project_id=project_id,
            doc_key="docs/sample",
            raw_markdown=first,
            source_sha256=_sha(first),
        )
        assert first_report.created is True
        doc = first_report.document

        second_report = import_service.import_or_update_markdown(
            session,
            project_id=project_id,
            doc_key="docs/sample",
            raw_markdown=second,
            source_sha256=_sha(second),
        )
        assert second_report.created is False
        assert second_report.document.row_id == doc.row_id

        model = session.get(DocumentModel, doc.row_id)
        assert model is not None
        assert model.title == "New title"
        assert model.type == "architecture"
        assert model.status == "active"
        assert model.owner == "team-b"
        assert model.sensitivity == "confidential"
        assert model.source_of_truth is True
        assert model.preamble == "Preamble v2."
        assert model.frontmatter_json["reviewed_on"] == "2026-06-05"
        assert model.content_sha256_head == _sha(second)
        assert model.projection_hash


def test_import_stores_effective_sensitivity_in_frontmatter_json(
    engine_with_schema,
) -> None:  # type: ignore[no-untyped-def]
    raw = "# Plain\n\n## Intro\n\nBody.\n"

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        report = import_service.import_or_update_markdown(
            session,
            project_id=project_id,
            doc_key="plain",
            raw_markdown=raw,
            source_sha256=_sha(raw),
        )

        assert report.created is True
        model = session.get(DocumentModel, report.document.row_id)
        assert model is not None
        assert model.sensitivity == "internal"
        assert model.frontmatter_json["sensitivity"] == "internal"
        # A default applied to an absent key is not a substitution — no warning.
        assert report.warnings == []


# ============================================================================ #
# ADO-015: the import stops bending metadata in silence                         #
# ============================================================================ #


def _import(session: Session, project_id: int, doc_key: str, raw: str) -> ImportReport:
    return import_service.import_or_update_markdown(
        session,
        project_id=project_id,
        doc_key=doc_key,
        raw_markdown=raw,
        source_sha256=_sha(raw),
    )


def test_corpus_types_are_stored_as_authored(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """`capability` / `audit-report` reach the DB intact, with nothing to report.

    These two are this repository's own documents — 13 and 23 of them — and
    every one landed in the DB as `module-spec` before ADO-015.
    """
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        for doc_key, doc_type in (
            ("cap", "capability"),
            ("rep", "audit-report"),
            ("des", "design"),
            ("jour", "journal"),
            ("pl", "plan"),
            ("an", "analysis"),
            ("res", "research"),
            ("aud", "audit"),
        ):
            report = _import(
                session, project_id, doc_key, f"---\ntype: {doc_type}\n---\n\n# T\n\nBody.\n"
            )
            model = session.get(DocumentModel, report.document.row_id)
            assert model is not None
            assert model.type == doc_type
            assert report.warnings == []


def test_unstorable_type_falls_back_but_says_so(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """A type no enum member matches still falls back — loudly.

    `kickoff-brief` exists in this repo's docs and is not a cod-doc type. The
    fallback is fine; doing it without a word is the bug.
    """
    raw = "---\ntype: kickoff-brief\n---\n\n# T\n\nBody.\n"
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        report = _import(session, project_id, "brief", raw)

        model = session.get(DocumentModel, report.document.row_id)
        assert model is not None
        assert model.type == "module-spec"
        assert [w.to_dict() for w in report.warnings] == [
            {
                "field": "type",
                "raw": "kickoff-brief",
                "applied": "module-spec",
                "reason": "unknown",
            }
        ]


def test_diataxis_frontmatter_maps_to_document_type(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """ADO-060 (friction #14): Orakul-style frontmatter without `type:` must
    not silently flatten to module-spec — `diataxis`/`quadrant` map loudly."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        cases = [
            ("tut", "diataxis", "tutorial", "guide"),
            ("how", "diataxis", "how-to", "guide"),
            ("exp", "quadrant", "explanation", "analysis"),
            ("ref", "diataxis", "reference", "module-spec"),
        ]
        for key, field, raw_value, expected in cases:
            report = _import(
                session, project_id, key, f"---\n{field}: {raw_value}\n---\n\n# T\n\nBody.\n"
            )
            model = session.get(DocumentModel, report.document.row_id)
            assert model is not None
            assert model.type == expected, (key, field, raw_value)
            assert [w.to_dict() for w in report.warnings] == [
                {"field": field, "raw": raw_value, "applied": expected, "reason": "alias"}
            ]


def test_diataxis_unknown_value_is_a_plain_unknown(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    raw = "---\ndiataxis: marinated\n---\n\n# T\n\nBody.\n"
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        report = _import(session, project_id, "odd-dt", raw)

        model = session.get(DocumentModel, report.document.row_id)
        assert model is not None
        assert model.type == "module-spec"
        assert [w.to_dict() for w in report.warnings] == [
            {"field": "diataxis", "raw": "marinated", "applied": "module-spec", "reason": "unknown"}
        ]


def test_explicit_type_wins_over_diataxis(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    raw = "---\ntype: vision\ndiataxis: tutorial\n---\n\n# T\n\nBody.\n"
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        report = _import(session, project_id, "both", raw)

        model = session.get(DocumentModel, report.document.row_id)
        assert model is not None
        assert model.type == "vision"
        assert report.warnings == []


def test_foreign_statuses_map_through_the_alias_table(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """`final` / `living` / `completed` / `stable` are renames, not draft documents.

    `done` and `resolved` used to be in this list; ADO-218 made them values of
    their own (see the tests below), so they no longer bend.
    """
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        for i, alien in enumerate(("final", "living", "completed", "stable")):
            report = _import(
                session, project_id, f"s{i}", f"---\nstatus: {alien}\n---\n\n# T\n\nBody.\n"
            )
            model = session.get(DocumentModel, report.document.row_id)
            assert model is not None
            assert model.status == "active", alien
            assert [w.to_dict() for w in report.warnings] == [
                {"field": "status", "raw": alien, "applied": "active", "reason": "alias"}
            ]


def test_status_outside_the_alias_table_is_a_plain_unknown(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    raw = "---\nstatus: marinated\n---\n\n# T\n\nBody.\n"
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        report = _import(session, project_id, "odd", raw)

        model = session.get(DocumentModel, report.document.row_id)
        assert model is not None
        assert model.status == "draft"
        assert [w.to_dict() for w in report.warnings] == [
            {"field": "status", "raw": "marinated", "applied": "draft", "reason": "unknown"}
        ]


@pytest.mark.parametrize(
    ("alien", "expected"),
    [
        ("specification", "module-spec"),
        ("convention", "standard"),
        ("requirements", "vision"),
        ("adr", "decision"),
    ],
)
def test_foreign_types_map_through_the_alias_table(  # type: ignore[no-untyped-def]
    engine_with_schema, alien: str, expected: str
) -> None:
    """ZeusLogic's own vocabulary, which its `docs_check` forbids rewriting.

    Before the type alias table every one of these became `module-spec` with
    `reason: unknown`, and drift reported the document forever.
    """
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        report = _import(session, project_id, "t", f"---\ntype: {alien}\n---\n\n# T\n\nBody.\n")

        model = session.get(DocumentModel, report.document.row_id)
        assert model is not None
        assert model.type == expected
        assert [w.to_dict() for w in report.warnings] == [
            {"field": "type", "raw": alien, "applied": expected, "reason": "alias"}
        ]


def test_reimport_maps_a_foreign_type_over_the_old_fallback(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """The update path takes the alias too, not the type already in the row.

    Rows imported before the table existed hold `module-spec`; a re-import of
    `type: convention` must move them to `standard`.
    """
    raw = "---\ntype: convention\n---\n\n# T\n\nBody.\n"
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        first = _import(session, project_id, "conv", raw)
        model = session.get(DocumentModel, first.document.row_id)
        assert model is not None
        model.type = "module-spec"
        session.flush()

        second = _import(session, project_id, "conv", raw.replace("Body.", "Body, edited."))

        assert second.created is False
        assert model.type == "standard"
        reported = {(w.field, w.raw, w.applied, w.reason) for w in second.warnings}
        assert ("type", "convention", "standard", "alias") in reported


def test_reimport_of_an_unstorable_type_keeps_reporting(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """The update path reports too — it was the one that made damage permanent.

    `_update_existing_document_metadata` defaults to the type already in the
    row, so a coercion applied once used to be re-applied on every re-import,
    indistinguishable from a value the author had chosen.
    """
    raw = "---\ntype: kickoff-brief\nstatus: living\n---\n\n# T\n\nBody.\n"
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        _import(session, project_id, "brief", raw)
        second = _import(session, project_id, "brief", raw)

        assert second.created is False
        reported = {(w.field, w.raw, w.applied, w.reason) for w in second.warnings}
        assert ("type", "kickoff-brief", "module-spec", "unknown") in reported
        assert ("status", "living", "active", "alias") in reported


def test_zairgrush_shaped_frontmatter_imports_without_coercing_the_type(
    engine_with_schema,  # type: ignore[no-untyped-def]
) -> None:
    """The pilot's own shape: `type: journal` + `status: living`, no owner.

    Exactly one warning — the status alias. Before ADO-015 this document
    became `module-spec` / `draft` with nothing said about either.
    """
    raw = """---
title: Рабочий журнал
type: journal
status: living
version: 0.18
---

# Рабочий журнал

## 2026-08-01

Запись.
"""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        report = import_service.import_or_update_markdown(
            session,
            project_id=project_id,
            doc_key="journal",
            raw_markdown=raw,
            author="human:test",
            source_sha256=_sha(raw),
        )

        model = session.get(DocumentModel, report.document.row_id)
        assert model is not None
        assert model.type == "journal"
        assert model.status == "active"
        assert model.owner == "human:test"
        assert [w.to_dict() for w in report.warnings] == [
            {"field": "status", "raw": "living", "applied": "active", "reason": "alias"}
        ]


def test_full_file_sha_import_reports_in_sync_for_large_files(
    tmp_path,
    engine_with_schema,  # type: ignore[no-untyped-def]
) -> None:
    """ADO-026: web bulk apply / scan_folder hash the FULL file, so a >4 KB
    doc imported with the file's sha reports in_sync in drift and unchanged
    in the next scan (with the old 4 KB head hash both broke)."""
    big = "# Big doc\n\n" + ("lorem ipsum dolor sit amet, consectetur\n" * 400)
    assert len(big.encode("utf-8")) > 4096
    (tmp_path / "big.md").write_text(big, encoding="utf-8")

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        report = import_service.import_or_update_markdown(
            session,
            project_id=project_id,
            doc_key="big",
            raw_markdown=big,
            author="human:test",
            source_sha256=import_service._file_sha256(tmp_path / "big.md"),
        )
        row_id = report.document.row_id

        from cod_doc.services import projection_service
        from cod_doc.services.projection_service import DriftStatus

        drift = projection_service.detect_project_drift(session, project_id, root_path=tmp_path)
        assert drift.counts[DriftStatus.IN_SYNC.value] == 1
        assert drift.counts[DriftStatus.EDITED_IN_PLACE.value] == 0
        assert drift.issues == []

        entries = import_service.scan_folder(session, project_id=project_id, root=tmp_path)
        by_key = {e.doc_key: e for e in entries}
        assert by_key["big"].status == "unchanged"

        model = session.get(DocumentModel, row_id)
        assert model is not None
        assert model.content_sha256_head == _sha(big)


def test_import_makes_doc_searchable_without_reindex(
    engine_with_schema,
) -> None:  # type: ignore[no-untyped-def]
    """ADO-030 (friction #5): import_or_update_markdown refreshes the FTS row
    in the same transaction — `search` finds the doc with no manual reindex,
    on both the create and the update path."""
    from cod_doc.services import search_service

    raw = """---
title: Swarm Notes
type: journal
---
# Swarm Notes

## Entry

The swarm coordination pulse settles eventually.
"""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        import_service.import_or_update_markdown(
            session,
            project_id=project_id,
            doc_key="journal",
            raw_markdown=raw,
            author="human:test",
        )

        hits = search_service.search(session, project_id=project_id, query="swarm", scope="doc")
        assert hits["total"] == 1
        assert hits["by_kind"]["doc"][0]["ref"] == "journal"

        updated = raw.replace("settles eventually", "settles deterministically")
        import_service.import_or_update_markdown(
            session,
            project_id=project_id,
            doc_key="journal",
            raw_markdown=updated,
            author="human:test",
        )
        hits = search_service.search(
            session, project_id=project_id, query="deterministically", scope="doc"
        )
        assert hits["total"] == 1
        # And the update path did not duplicate the index row.
        hits = search_service.search(session, project_id=project_id, query="swarm", scope="doc")
        assert hits["total"] == 1


# ── ADO-055: update-путь не теряет секции молча ──────────────────────────────

_UPDATE_MD = """---
title: Updatable
type: guide
---
# Updatable

## Intro

Body v1.
"""


def test_update_path_reports_patch_failure(
    engine_with_schema,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """Реальный сбой patch_section (не «секции нет») — warning, не молчание."""
    from cod_doc.services import doc_service

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        import_service.import_or_update_markdown(
            session,
            project_id=project_id,
            doc_key="upd",
            raw_markdown=_UPDATE_MD,
            author="human:test",
        )

        def _broken_patch(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(doc_service, "patch_section", _broken_patch)
        report = import_service.import_or_update_markdown(
            session,
            project_id=project_id,
            doc_key="upd",
            raw_markdown=_UPDATE_MD.replace("Body v1.", "Body v2."),
            author="human:test",
        )

    assert report.created is False
    section_warnings = [w for w in report.warnings if w.field == "section:intro"]
    assert len(section_warnings) == 1
    assert section_warnings[0].raw == "RuntimeError"
    assert section_warnings[0].applied == "skipped"


def test_update_path_reports_add_failure(
    engine_with_schema,
    monkeypatch,  # type: ignore[no-untyped-def]
) -> None:
    """Новая секция, которую не удалось добавить, видна в warnings."""
    from cod_doc.services import doc_service

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        import_service.import_or_update_markdown(
            session,
            project_id=project_id,
            doc_key="upd",
            raw_markdown=_UPDATE_MD,
            author="human:test",
        )

        def _broken_add(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise RuntimeError("schema mismatch")

        monkeypatch.setattr(doc_service, "add_section", _broken_add)
        report = import_service.import_or_update_markdown(
            session,
            project_id=project_id,
            doc_key="upd",
            raw_markdown=_UPDATE_MD + "\n## Second\n\nNew section body.\n",
            author="human:test",
        )

    assert report.created is False
    section_warnings = [w for w in report.warnings if w.field == "section:second"]
    assert len(section_warnings) == 1
    assert section_warnings[0].applied == "skipped"


def test_authoritative_is_stored_as_authored(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """ADO-092: the status the corpora actually write, no longer coerced.

    Before this, `authoritative` fell past the alias table into the unknown
    fallback and every import wrote `draft`. In the Gateway pilot that was 36
    documents, including all 24 ADRs and the canonical architecture document —
    and because `doc drift` compares content and not frontmatter, every report
    called them synchronised while it happened.
    """
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        report = _import(
            session, project_id, "canon", "---\nstatus: authoritative\n---\n\n# T\n\nBody.\n"
        )
        model = session.get(DocumentModel, report.document.row_id)
        assert model is not None
        assert model.status == "authoritative"
        # Stored as authored, so nothing was bent and nothing is reported.
        assert report.warnings == []


def test_authoritative_survives_a_reimport(engine_with_schema) -> None:  # type: ignore[no-untyped-def]
    """The update path, not only create — that is where the pilot lost it.

    Its 36 documents went in through the very first `import docs`, and every
    later per-file import kept writing `draft` over the row.
    """
    raw = "---\nstatus: authoritative\n---\n\n# T\n\nBody.\n"
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        _import(session, project_id, "canon", raw)
        report = _import(session, project_id, "canon", raw)
        model = session.get(DocumentModel, report.document.row_id)
        assert model is not None
        assert model.status == "authoritative"
        assert report.warnings == []


@pytest.mark.parametrize("status", ["resolved", "done"])
def test_terminal_work_statuses_are_stored_as_authored(engine_with_schema, status: str) -> None:  # type: ignore[no-untyped-def]
    """ADO-218: a closed audit (`resolved`) and a closed plan (`done`) keep their status.

    Before, the alias table stored both as `active`: the DB could not tell a
    closed audit from a live one, and every such file was metadata drift.
    Checked on the update path too — re-imports are where a coercion sticks.
    """
    raw = f"---\nstatus: {status}\n---\n\n# T\n\nBody.\n"
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        project_id = _seed_project(session)
        for _ in range(2):
            report = _import(session, project_id, "closed", raw)
            model = session.get(DocumentModel, report.document.row_id)
            assert model is not None
            assert model.status == status
            assert report.warnings == []


def test_scan_and_cli_import_agree_on_the_document_of_a_file(
    tmp_path,  # type: ignore[no-untyped-def]
    engine_with_schema,  # type: ignore[no-untyped-def]
) -> None:
    """WRK-005: ключ с ``docs/`` из CLI скан считал другим документом — и наоборот."""
    from cod_doc.services import restate_importer

    (tmp_path / "docs").mkdir()
    for rel in ("docs/a.md", "docs/old.md", "docs/README.md", "README.md"):
        (tmp_path / rel).write_text(f"# {rel}\n", encoding="utf-8")

    with transactional(make_session_factory(engine_with_schema)) as session:
        project_id = _seed_project(session)

        def statuses() -> dict[str, str]:
            found = import_service.scan_folder(session, project_id=project_id, root=tmp_path)
            return {e.doc_key: e.status for e in found}

        # Прежний импорт из браузера: ключ без docs/ и путь по умолчанию.
        for key, rel in (("old", "docs/old.md"), ("README", "README.md")):
            import_service.import_or_update_markdown(
                session,
                project_id=project_id,
                doc_key=key,
                raw_markdown=(tmp_path / rel).read_text(encoding="utf-8"),
                source_sha256=import_service._file_sha256(tmp_path / rel),
            )
        assert statuses() == {
            "docs/a": "new",
            "docs/README": "new",
            "README": "unchanged",
            "old": "unchanged",
        }

        summary = restate_importer.import_docs(session, repo_root=tmp_path, project_id=project_id)
        assert sorted(summary.files) == ["docs/README.md", "docs/a.md"]
        assert set(statuses().values()) == {"unchanged"}
        files = import_service.ProjectFiles(session, project_id, tmp_path)
        assert files.key_for("docs/a.md") == "docs/a"
        assert files.key_for("docs/old.md") == "old"
