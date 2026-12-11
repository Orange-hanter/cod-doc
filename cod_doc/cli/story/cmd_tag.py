"""`story tag` — заменить теги истории (RFC 42 §3.3, PER-004)."""

from __future__ import annotations

import json as _json
import sys
from typing import TYPE_CHECKING

import click

from cod_doc.cli._common import require_project_id as _require_project_id

from ._common import _make_session, console
from ._group import story

if TYPE_CHECKING:
    from cod_doc.config import Config


@story.command("tag")
@click.argument("story_id")
@click.argument("tags", nargs=-1)
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--clear", is_flag=True, help="Remove all tags")
@click.option("--author", default="cli", show_default=True)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def story_tag(
    ctx: click.Context,
    story_id: str,
    tags: tuple[str, ...],
    project: str,
    clear: bool,
    author: str,
    as_json: bool,
) -> None:
    """Replace STORY_ID's tags with TAGS (e.g. market:ru legal:entity), or --clear them."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import story_service
    from cod_doc.services.story_service import StoryNotFoundError
    from cod_doc.services.validation import ValidationError

    if clear == bool(tags):
        # Пустой список без --clear снёс бы теги по опечатке в команде.
        console.print("[red]Pass TAGS or --clear, not both and not neither.[/red]")
        sys.exit(1)

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)
    try:
        with transactional(sf) as session:
            result = story_service.set_tags(
                session,
                project_id=_require_project_id(session, project),
                story_id=story_id,
                tags=list(tags),
                author=author,
            )
    except ValidationError as exc:
        console.print(f"[red]Validation error: {exc}[/red]")
        sys.exit(1)
    except StoryNotFoundError:
        console.print(f"[red]Story '{story_id}' not found.[/red]")
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps({"story_id": story_id, "tags": result}, ensure_ascii=False))
        return
    console.print(f"[green]✅ {story_id} tags: {', '.join(result) or '—'}[/green]")
