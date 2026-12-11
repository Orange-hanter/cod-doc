"""`story persona-normalize` — черновик файла сопоставления ролей (RFC 42 §4.1, PER-006)."""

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


@story.command("persona-normalize")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option(
    "--draft",
    "out",
    required=True,
    type=click.Path(dir_okay=False, path_type=Path),
    help="Write the mapping draft here; the DB is not changed",
)
@click.option(
    "--config",
    "config_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Read personas/qualifiers/flags/beneficiaries from this map file",
)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def story_persona_normalize(
    ctx: click.Context, project: str, out: Path, config_path: Path | None, as_json: bool
) -> None:
    """Draft the role map: one row per distinct story persona string (read-only)."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import persona_normalize

    try:
        config = (
            persona_normalize.load_config(config_path.read_text(encoding="utf-8"))
            if config_path
            else None
        )
    except persona_normalize.NormalizeError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    cfg: Config = ctx.obj["config"]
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
