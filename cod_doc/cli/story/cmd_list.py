"""`story list` — list all user stories for a project."""

from __future__ import annotations

import json as _json
import sys
from typing import TYPE_CHECKING

import click
from rich.markup import escape
from rich.table import Table

from cod_doc.cli._common import require_project_id as _require_project_id

from ._common import _STATUS_ICON, _make_session, console
from ._group import story

if TYPE_CHECKING:
    from cod_doc.config import Config


@story.command("list")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option(
    "--persona", default=None, help="Only stories where this role acts or is the addressee"
)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def story_list(ctx: click.Context, project: str, persona: str | None, as_json: bool) -> None:
    """List user stories for a project."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import story_service
    from cod_doc.services.story_service import StoryPersonasError

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    try:
        with transactional(sf) as session:
            project_id = _require_project_id(session, project)
            stories = story_service.list_for_project(session, project_id, persona=persona)
            roles = story_service.role_labels(session, project_id=project_id, stories=stories)
    except StoryPersonasError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)

    if as_json:
        click.echo(
            _json.dumps(
                [
                    {
                        "story_id": s.story_id,
                        **roles[s.story_id],
                        "narrative": s.narrative,
                        "status": s.status.value,
                        "priority": s.priority.value,
                    }
                    for s in stories
                ],
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    if not stories:
        console.print("[dim]No stories found.[/dim]")
        return

    table = Table(title=f"Stories — {project}", show_header=True)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Status", width=12)
    table.add_column("Priority", width=10)
    table.add_column("Persona", width=20)
    table.add_column("Narrative")
    for s in stories:
        icon = _STATUS_ICON.get(s.status.value, "⚪")
        table.add_row(
            s.story_id,
            f"{icon} {s.status.value}",
            s.priority.value,
            escape(roles[s.story_id]["persona"]),
            s.narrative[:80] + ("…" if len(s.narrative) > 80 else ""),
        )
    console.print(table)
