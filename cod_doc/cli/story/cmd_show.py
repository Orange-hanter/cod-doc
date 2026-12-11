"""`story show` — details of a single story (acceptance + links)."""

from __future__ import annotations

import json as _json
import sys
from typing import TYPE_CHECKING

import click
from rich.markup import escape

from cod_doc.cli._common import require_project_id as _require_project_id

from ._common import _STATUS_ICON, _make_session, console
from ._group import story

if TYPE_CHECKING:
    from cod_doc.config import Config
    from cod_doc.services.story_service import StoryRoles


@story.command("show")
@click.argument("story_id")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def story_show(ctx: click.Context, story_id: str, project: str, as_json: bool) -> None:
    """Show details of a single story, including acceptance criteria and links."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import story_service

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    acceptance = []
    links = []
    tags: list[str] = []
    roles: StoryRoles = {"persona": "", "acted_by": [], "concerns": []}
    section_key: str | None = None
    section_title: str | None = None
    with transactional(sf) as session:
        project_id = _require_project_id(session, project)
        s = story_service.get(session, story_id, project_id=project_id)
        if s is not None:
            acceptance = story_service.list_acceptance(session, story_id, project_id=project_id)
            links = story_service.list_links(session, story_id, project_id=project_id)
            tags = story_service.get_tags(session, project_id=project_id, story_id=story_id)
            roles = story_service.role_labels(session, project_id=project_id, stories=[s])[
                s.story_id
            ]
            if s.section_id is not None:
                # Одна история — одна секция: точечное чтение, а не выгрузка
                # всех секций проекта (ADO-159).
                sec = story_service.get_section_by_id(session, s.section_id, project_id=project_id)
                if sec is not None:
                    section_key, section_title = sec.key, sec.title

    if s is None:
        console.print(f"[red]Story '{story_id}' not found.[/red]")
        sys.exit(1)

    if as_json:
        click.echo(
            _json.dumps(
                {
                    "story_id": s.story_id,
                    "narrative": s.narrative,
                    "status": s.status.value,
                    "priority": s.priority.value,
                    "section": section_key,
                    "tags": tags,
                    **roles,
                    "acceptance": [
                        {
                            "position": a.position,
                            "criterion": a.criterion,
                            "met": a.met,
                            "superseded_by": a.superseded_by,
                        }
                        for a in acceptance
                    ],
                    "links": [
                        {
                            "to_kind": lk.to_kind.value,
                            "to_ref": lk.to_ref,
                            "relation": lk.relation.value,
                        }
                        for lk in links
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    icon = _STATUS_ICON.get(s.status.value, "⚪")
    console.rule(f"[bold cyan]{s.story_id}[/bold cyan]")
    console.print(f"  Status:   {icon} {s.status.value}")
    console.print(f"  Priority: {s.priority.value}")
    console.print(f"  Persona:  {escape(roles['persona'])}")
    if section_key:
        console.print(f"  Section:  {section_key} «{section_title}»")
    for label, items in (("Acted by", roles["acted_by"]), ("Concerns", roles["concerns"])):
        if items:
            names = ", ".join(f"{r['title']} ({r['key']})" for r in items)
            console.print(f"  {label + ':':<10}{escape(names)}")
    if tags:
        console.print(f"  Tags:     {escape(', '.join(tags))}")
    console.print(f"\n[bold]Narrative:[/bold]\n  {s.narrative}")

    if acceptance:
        console.print("\n[bold]Acceptance criteria:[/bold]")
        for a in acceptance:
            mark = "[green]✓[/green]" if a.met else "[dim]○[/dim]"
            if a.superseded_by:
                mark = f"[dim]⤳ {escape(a.superseded_by)}[/dim]"
            console.print(f"  {mark} \\[{a.position}] {escape(a.criterion)}")

    if links:
        console.print("\n[bold]Links:[/bold]")
        for lk in links:
            console.print(f"  {lk.relation.value}: {lk.to_kind.value}:{lk.to_ref}")
