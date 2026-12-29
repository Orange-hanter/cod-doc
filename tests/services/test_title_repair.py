"""DEBT-116/117: H1 после баннера даёт название, разбор заголовка линейный."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner
from sqlalchemy import func, select

from cod_doc.api.web.markdown import outline, render_markdown
from cod_doc.cli.doc import doc
from cod_doc.config import Config, ProjectEntry
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import DocumentModel, ProjectModel, RevisionModel
from cod_doc.services import import_service, title_repair_service
from cod_doc.services import projection_service as proj
from cod_doc.services.markdown_parse import heading_line, parse_markdown
from cod_doc.services.projection_service import DriftStatus

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

BANNER = "> Черновик\n\n# Домен «Пульт»\n\nТекст.\n\n## Раздел\n\nТело.\n"
AFTER_META = "---\ntype: guide\nstatus: draft\nowner: docs\n---\n\n" + BANNER
PLAIN = "Без заголовка.\n\n## Раздел\n\nТело.\n"
NAMED_IN_FILE = "---\ntitle: 04-named\ntype: guide\n---\n\n> Баннер\n\n# Другое\n\nТекст.\n"
OLD_DATE = datetime(2026, 1, 2, tzinfo=UTC)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("# Имя", (1, "Имя")),
        ("## foo ##  ", (2, "foo")),
        ("# Про C#", (1, "Про C#")),
        ("### a # b", (3, "a # b")),
        ("#тег", None),
        ("## ##", None),
        ("#  ", None),
        ("####### семь", None),
        (" # отступ", None),
    ],
)
def test_heading_line(line: str, expected: tuple[int, str] | None) -> None:
    assert heading_line(line) == expected


def test_long_run_of_spaces_does_not_hang_any_parser() -> None:
    text = "# а" + " " * 20_000 + "б\n\n## а" + " " * 20_000 + "б\n\nтекст\n"
    started = time.perf_counter()
    assert parse_markdown(text).title_h1
    outline(text)
    render_markdown(text)
    assert time.perf_counter() - started < 1


def _project(session: Session, root: Path) -> ProjectId:
    model = ProjectModel(slug="p", title="P", root_path=str(root), config_json={})
    session.add(model)
    session.flush()
    return model.row_id


def _import(session: Session, pid: ProjectId, root: Path, name: str, raw: str) -> DocumentModel:
    (root / f"{name}.md").write_text(raw, encoding="utf-8")
    report = import_service.import_or_update_markdown(
        session,
        project_id=pid,
        doc_key=name,
        raw_markdown=raw,
        fallback_title=name,
        path=f"{name}.md",
        source_sha256=import_service._file_sha256(root / f"{name}.md"),
    )
    model = session.get(DocumentModel, report.document.row_id)
    assert model is not None
    return model


@pytest.mark.parametrize("raw", [BANNER, AFTER_META], ids=["banner", "frontmatter"])
def test_import_takes_title_from_h1_below_banner(
    engine_with_schema: Engine, tmp_path: Path, raw: str
) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session, tmp_path)
        for _ in range(2):  # создание и повторный импорт — разные ветки
            model = _import(session, pid, tmp_path, "01-pulse", raw)
            assert model.title == "Домен «Пульт»"
            assert proj.render_markdown(session, model.row_id) == raw


def _seed(session: Session, root: Path) -> ProjectId:
    pid = _project(session, root)
    for name, raw in (
        ("01-pulse", AFTER_META),
        ("02-plain", PLAIN),
        ("03-own", BANNER),
        ("04-named", NAMED_IN_FILE),
        ("05-authored", BANNER),
    ):
        model = _import(session, pid, root, name, raw)
        model.last_updated = OLD_DATE
        if name != "03-own":
            model.title = name  # так записывал импорт до DEBT-116
        else:
            model.title = "Своё название"
        if name == "05-authored":
            model.title_in_body = None  # форма файла неизвестна
    session.flush()
    return pid


def test_restore_titles_keeps_projection_and_date(
    engine_with_schema: Engine, tmp_path: Path
) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
    with transactional(factory) as session:
        pulse = session.scalars(select(DocumentModel).filter_by(doc_key="01-pulse")).one()
        before = proj.render_markdown(session, pulse.row_id)
        drift = proj.detect_drift(session, pulse.row_id, root_path=tmp_path).status
        assert drift is DriftStatus.IN_SYNC
        revisions = session.scalar(select(func.count()).select_from(RevisionModel)) or 0

        result = title_repair_service.restore_titles(session, project_id=pid, author="human:test")

        assert result.restored == [("01-pulse", "01-pulse", "Домен «Пульт»")]
        assert result.skipped == [
            ("02-plain", "no_heading"),
            ("04-named", "title_in_file"),
            ("05-authored", "title_in_file"),
        ]
        session.refresh(pulse)
        assert pulse.title == "Домен «Пульт»"
        assert pulse.last_updated.replace(tzinfo=UTC) == OLD_DATE
        assert proj.render_markdown(session, pulse.row_id) == before
        assert proj.detect_drift(session, pulse.row_id, root_path=tmp_path).status is drift
        assert session.scalar(select(func.count()).select_from(RevisionModel)) == revisions + 1
        again = title_repair_service.restore_titles(session, project_id=pid, author="human:test")
        assert again.restored == []


def test_cli_plans_by_default_and_writes_with_apply(
    engine_with_schema: Engine, tmp_path: Path
) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        _seed(session, tmp_path)
    cfg = Config(api_key="k", model="m", base_url="https://x")
    entry = ProjectEntry(name="p", path=str(tmp_path), db_url=str(engine_with_schema.url))
    cfg.projects = [entry.model_dump()]

    def titles() -> list[str]:
        with factory() as session:
            return list(session.scalars(select(DocumentModel.title)))

    def run(*args: str) -> dict[str, object]:
        out = CliRunner().invoke(
            doc, ["restore-titles", "-p", "p", "--json", *args], obj={"config": cfg}
        )
        assert out.exit_code == 0, out.output
        payload: dict[str, object] = json.loads(out.output)
        return payload

    planned = run()
    assert planned["dry_run"] is True
    assert "Домен «Пульт»" not in titles()
    applied = run("--apply")
    assert applied["restored"] == planned["restored"]
    assert "Домен «Пульт»" in titles()
