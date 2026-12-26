"""`story persona-normalize` — черновик (PER-006) и запись (PER-007) файла сопоставления ролей.

RFC 42 §4.1. ``--draft`` и ``--apply`` взаимоисключающие, нужен ровно один.
"""

from __future__ import annotations

import json as _json
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import click
from rich.markup import escape

from cod_doc.cli._common import require_project_id as _require_project_id

from ._common import _make_session, console
from ._group import story

if TYPE_CHECKING:
    from cod_doc.config import Config
    from cod_doc.services.persona_normalize import ApplySummaryPayload


@story.command("persona-normalize")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option(
    "--draft",
    "out",
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the mapping draft here; the DB is not changed",
)
@click.option(
    "--apply",
    "map_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Write the reviewed map file to the DB in one transaction",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Draft: read personas/qualifiers/flags/beneficiaries from this map file",
)
@click.option("--dry-run", is_flag=True, default=False, help="Apply: run and roll back")
@click.option("--author", default="cli", show_default=True)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def story_persona_normalize(
    ctx: click.Context,
    project: str,
    out: Path | None,
    map_path: Path | None,
    config_path: Path | None,
    dry_run: bool,
    author: str,
    as_json: bool,
) -> None:
    """Draft the role map (read-only) or apply a reviewed one (--apply)."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import persona_normalize

    if (out is None) == (map_path is None):
        raise click.UsageError("нужен ровно один из --draft и --apply")
    if map_path is not None and config_path is not None:
        raise click.UsageError("--config — только для --draft")
    if dry_run and map_path is None:
        raise click.UsageError("--dry-run — только для --apply")
    cfg: Config = ctx.obj["config"]
    try:
        if map_path is not None:
            text = map_path.read_text(encoding="utf-8")
            with transactional(_make_session(project, cfg)) as session:
                summary = persona_normalize.apply(
                    session, _require_project_id(session, project), text, author, dry_run=dry_run
                )
            _print_apply(summary, dry_run=dry_run, as_json=as_json)
            return
        assert out is not None
        config = (
            persona_normalize.load_config(config_path.read_text(encoding="utf-8"))
            if config_path
            else None
        )
    except persona_normalize.NormalizeError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    with transactional(_make_session(project, cfg)) as session:
        result = persona_normalize.draft(session, _require_project_id(session, project), config)
    out.write_text(persona_normalize.render(result), encoding="utf-8")

    if as_json:
        click.echo(_json.dumps({"path": str(out), **result.summary}))
        return
    s = result.summary
    console.print(
        f"{escape(str(out))}: rows {s['rows']}, stories {s['stories']}, "
        f"review {s['review']}, unresolved {s['unresolved']}"
    )


def _print_apply(summary: ApplySummaryPayload, *, dry_run: bool, as_json: bool) -> None:
    if as_json:
        click.echo(_json.dumps({"dry_run": dry_run, **summary}, ensure_ascii=False))
        return
    counts = ", ".join(
        f"{k} {v}" for k, v in summary.items() if k not in {"stories_skipped", "unresolved"}
    )
    console.print(("dry run: " if dry_run else "") + counts)
    for name in ("stories_skipped", "unresolved"):
        if items := summary[name]:
            console.print(f"{name}: {escape(_json.dumps(items, ensure_ascii=False))}")
