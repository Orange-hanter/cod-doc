"""`doc restore-titles` — названия вместо имён файлов (зеркало MCP, DEBT-116)."""

from __future__ import annotations

import json as _json
from typing import TYPE_CHECKING

import click

from ._common import _make_session, _require_project_id
from ._group import doc

if TYPE_CHECKING:
    from cod_doc.config import Config


@doc.command("restore-titles")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--apply", "apply_", is_flag=True, default=False, help="Write; default is a plan")
@click.option("--author", default="cli", show_default=True)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def doc_restore_titles(
    ctx: click.Context, project: str, apply_: bool, author: str, as_json: bool
) -> None:
    """Replace titles that are just the file name with the H1 from the body.

    Older imports missed an H1 that follows a banner or a blank line. Exported
    files do not change; prints a plan unless --apply is given.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import title_repair_service

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)
    with transactional(sf, commit=apply_) as session:
        project_id = _require_project_id(session, project)
        result = title_repair_service.restore_titles(session, project_id=project_id, author=author)

    if as_json:
        payload = {
            "restored": [r._asdict() for r in result.restored],
            "skipped": [s._asdict() for s in result.skipped],
            "dry_run": not apply_,
        }
        click.echo(_json.dumps(payload, indent=2, ensure_ascii=False))
        return
    for item in result.restored:
        click.echo(f"{item.doc_key}: {item.old!r} → {item.new!r}")
    for skip in result.skipped:
        click.echo(f"{skip.doc_key}: пропущен ({skip.reason})")
    done = "исправлено" if apply_ else "к исправлению (запись — с --apply)"
    click.echo(f"{done}: {len(result.restored)}, пропущено: {len(result.skipped)}")
