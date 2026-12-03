"""`story update-criterion` / `remove-criterion` / `supersede-criterion` — правка критерия.

Адрес критерия — ``position`` (см. ``story show``): правка текста его не
меняет, удаление не перенумеровывает соседей.
"""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import click
from rich.markup import escape

from cod_doc.cli._common import require_project_id as _require_project_id

from ._common import _make_session, console
from ._group import story

if TYPE_CHECKING:
    from cod_doc.config import Config


@story.command("update-criterion")
@click.argument("story_id")
@click.argument("position", type=int)
@click.argument("criterion")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None)
@click.pass_context
def story_update_criterion(
    ctx: click.Context,
    story_id: str,
    position: int,
    criterion: str,
    project: str,
    author: str,
    reason: str | None,
) -> None:
    """Reword acceptance criterion POSITION of STORY_ID (met flag is kept)."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import story_service
    from cod_doc.services.story_service import AcceptanceNotFoundError, StoryNotFoundError

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    try:
        with transactional(sf) as session:
            ac = story_service.update_criterion(
                session,
                project_id=_require_project_id(session, project),
                story_id=story_id,
                position=position,
                criterion=criterion,
                author=author,
                reason=reason,
            )
    except StoryNotFoundError:
        console.print(f"[red]Story '{escape(story_id)}' not found.[/red]")
        sys.exit(1)
    except AcceptanceNotFoundError:
        console.print(
            f"[red]Story '{escape(story_id)}' has no criterion at position {position}.[/red]"
        )
        sys.exit(1)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        sys.exit(1)

    console.print(f"[green]✅ {escape(story_id)}\\[{ac.position}] updated[/green]")
    console.print(f"   {ac.criterion}", markup=False)


@story.command("remove-criterion")
@click.argument("story_id")
@click.argument("position", type=int)
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None)
@click.pass_context
def story_remove_criterion(
    ctx: click.Context,
    story_id: str,
    position: int,
    project: str,
    author: str,
    reason: str | None,
) -> None:
    """Remove acceptance criterion POSITION of STORY_ID (others keep positions)."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import story_service
    from cod_doc.services.story_service import AcceptanceNotFoundError, StoryNotFoundError

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    try:
        with transactional(sf) as session:
            ac = story_service.remove_criterion(
                session,
                project_id=_require_project_id(session, project),
                story_id=story_id,
                position=position,
                author=author,
                reason=reason,
            )
    except StoryNotFoundError:
        console.print(f"[red]Story '{escape(story_id)}' not found.[/red]")
        sys.exit(1)
    except AcceptanceNotFoundError:
        console.print(
            f"[red]Story '{escape(story_id)}' has no criterion at position {position}.[/red]"
        )
        sys.exit(1)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)

    console.print(f"[green]✅ Removed {escape(story_id)}\\[{ac.position}]:[/green]")
    console.print(f"   {ac.criterion}", markup=False)


@story.command("supersede-criterion")
@click.argument("story_id")
@click.argument("position", type=int)
@click.argument("superseded_by", required=False)
@click.option("--clear", is_flag=True, help="Put the criterion back in force")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None)
@click.pass_context
def story_supersede_criterion(
    ctx: click.Context,
    story_id: str,
    position: int,
    superseded_by: str | None,
    clear: bool,
    project: str,
    author: str,
    reason: str | None,
) -> None:
    """Mark criterion POSITION of STORY_ID superseded by SUPERSEDED_BY.

    SUPERSEDED_BY is `<story_id>#<position>` (replacing criterion) or `<story_id>`
    (story it moved to). A superseded criterion leaves the coverage denominator;
    --clear puts it back in force.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import story_service
    from cod_doc.services.story_service import AcceptanceNotFoundError, StoryNotFoundError

    if clear == (superseded_by is not None):
        console.print("[red]Give SUPERSEDED_BY or --clear (exactly one).[/red]")
        sys.exit(2)

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    try:
        with transactional(sf) as session:
            ac = story_service.set_criterion_superseded(
                session,
                project_id=_require_project_id(session, project),
                story_id=story_id,
                position=position,
                superseded_by=superseded_by,
                author=author,
                reason=reason,
            )
    except StoryNotFoundError as exc:
        console.print(f"[red]Story '{escape(str(exc.args[0]))}' not found.[/red]")
        sys.exit(1)
    except AcceptanceNotFoundError as exc:
        console.print(f"[red]No acceptance criterion {escape(str(exc.args[0]))}.[/red]")
        sys.exit(1)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)

    state = f"superseded by {ac.superseded_by}" if ac.superseded_by else "back in force"
    console.print(f"[green]✅ {escape(story_id)}\\[{ac.position}] {escape(state)}[/green]")
    console.print(f"   {ac.criterion}", markup=False)
