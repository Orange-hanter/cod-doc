"""`story personas` — заменить исполнителей и адресатов истории (RFC 42 §3.4, PER-005)."""

from __future__ import annotations

import json as _json
import sys
from typing import TYPE_CHECKING

import click
from rich.markup import escape

from cod_doc.cli._common import require_project_id as _require_project_id

from ._common import _make_session, console
from ._group import story

if TYPE_CHECKING:
    from cod_doc.config import Config


@story.command("personas")
@click.argument("story_id")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option(
    "--acted-by", "acted_by", multiple=True, help="Acting role: key, title or alias (repeatable)"
)
@click.option(
    "--concerns", multiple=True, help="Role in whose interest: key, title or alias (repeatable)"
)
@click.option("--author", default="cli", show_default=True)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def story_personas(
    ctx: click.Context,
    story_id: str,
    project: str,
    acted_by: tuple[str, ...],
    concerns: tuple[str, ...],
    author: str,
    as_json: bool,
) -> None:
    """Replace STORY_ID's roles: --acted-by (at least one) and --concerns."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import story_service
    from cod_doc.services.story_service import StoryNotFoundError, StoryPersonasError

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)
    try:
        with transactional(sf) as session:
            result = story_service.set_personas(
                session,
                project_id=_require_project_id(session, project),
                story_id=story_id,
                acted_by=list(acted_by),
                concerns=list(concerns),
                author=author,
            )
    except StoryPersonasError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)
    except StoryNotFoundError:
        console.print(f"[red]Story '{story_id}' not found.[/red]")
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(result, ensure_ascii=False))
        return
    for label in ("acted_by", "concerns"):
        items = result[label]
        assert isinstance(items, list)
        names = ", ".join(r["title"] for r in items) or "—"
        console.print(f"[green]{story_id} {label}: {escape(names)}[/green]")
