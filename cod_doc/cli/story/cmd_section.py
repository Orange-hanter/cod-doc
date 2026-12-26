"""`story section` / `story set-section` — реестр секций и привязка истории."""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING

import click

from cod_doc.cli._common import printable, require_project_id_click
from cod_doc.cli._common import require_project_id as _require_project_id

from ._common import _make_session, console
from ._group import story

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from sqlalchemy.orm import Session

    from cod_doc.config import Config
    from cod_doc.domain.ids import ProjectId

_JSON = click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
_REASON = click.option("--reason", default=None)


@contextmanager
def _section_session(project: str, ctx: click.Context) -> Iterator[tuple[Session, ProjectId]]:
    """Транзакция проекта; отказ сервиса — одно сообщение и код 1, без traceback."""
    from cod_doc.infra.db import transactional
    from cod_doc.services.story_service import SectionNotFoundError

    try:
        with transactional(_make_session(project, ctx.obj["config"])) as session:
            yield session, require_project_id_click(session, project)
    except SectionNotFoundError as exc:
        raise click.ClickException(f"Section '{exc.args[0]}' not found in {project}.") from None
    except (LookupError, ValueError) as exc:
        raise click.ClickException(str(exc)) from None


def _emit(payload: object) -> None:
    """``--json`` идёт через click.echo: rich перенёс бы и разметил значения (ADO-176)."""
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


def _echo_section(sec: Mapping[str, object]) -> None:
    for field, value in sec.items():
        if value is not None:
            click.echo(f"{field}: {printable(str(value))}")


@story.group("section")
def story_section() -> None:
    """Manage story sections (product modules)."""


@story_section.command("add")
@click.argument("key")
@click.argument("title")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--position", type=int, default=None, help="Order; defaults to end of list")
@click.option("--responsibility", default=None, help="What the module is responsible for")
@click.option("--out-of-scope", default=None, help="What it is explicitly not responsible for")
@click.option("--spec-doc", default=None, help="doc_key of the document with current behaviour")
@click.option("--author", default="cli", show_default=True)
@click.pass_context
def section_add(
    ctx: click.Context,
    key: str,
    title: str,
    project: str,
    position: int | None,
    responsibility: str | None,
    out_of_scope: str | None,
    spec_doc: str | None,
    author: str,
) -> None:
    """Create a story section. KEY is a slug: lowercase, digits, dashes."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import story_service
    from cod_doc.services.doc_errors import DocumentNotFoundError
    from cod_doc.services.story_service import SectionAlreadyExistsError
    from cod_doc.services.validation import ValidationError

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    try:
        with transactional(sf) as session:
            project_id = _require_project_id(session, project)
            section = story_service.create_section(
                session,
                project_id=project_id,
                key=key,
                title=title,
                position=position,
                responsibility=responsibility,
                out_of_scope=out_of_scope,
                spec_doc_key=spec_doc,
                author=author,
            )
    except ValidationError as exc:
        console.print(f"[red]Validation error: {exc}[/red]")
        sys.exit(1)
    except SectionAlreadyExistsError:
        console.print(f"[red]Section '{key}' already exists in {project}.[/red]")
        sys.exit(1)
    except DocumentNotFoundError:
        raise click.ClickException(f"Document '{spec_doc}' not found in {project}.") from None

    console.print(
        f"[green]✅ Created section [bold]{section.key}[/bold] "
        f"«{section.title}» at position {section.position}[/green]"
    )


@story_section.command("list")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def section_list(ctx: click.Context, project: str, as_json: bool) -> None:
    """List story sections with their story counts."""
    from rich.table import Table

    from cod_doc.infra.db import transactional
    from cod_doc.services import story_service
    from cod_doc.services.serializers import story_section_to_dict

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    with transactional(sf) as session:
        project_id = _require_project_id(session, project)
        sections = story_service.list_sections(session, project_id)
        all_stories = story_service.list_for_project(session, project_id)

    counts: dict[int | None, int] = {}
    for st in all_stories:
        counts[st.section_id] = counts.get(st.section_id, 0) + 1
    unsectioned = counts.get(None, 0)

    if as_json:
        # ADO-176: машинный вывод — через click.echo, НЕ через rich.
        # `rich.Console` переносит строку по ширине терминала и рвёт JSON
        # внутри строкового значения; заголовки секций русские и длинные,
        # так что до переноса тут недалеко. Гейт —
        # tests/cli/test_json_output_is_parseable.py.
        _emit(
            [
                {**story_section_to_dict(sec), "stories": counts.get(sec.row_id, 0)}
                for sec in sections
            ]
            + [{"key": None, "title": "No section", "position": None, "stories": unsectioned}]
        )
        return

    table = Table(title=f"Story sections — {project}")
    table.add_column("Key", style="cyan")
    table.add_column("Title")
    table.add_column("Pos", justify="right")
    table.add_column("Stories", justify="right")
    for sec in sections:
        table.add_row(sec.key, sec.title, str(sec.position), str(counts.get(sec.row_id, 0)))
    if unsectioned:
        table.add_row("[dim]—[/dim]", "[dim]No section[/dim]", "", str(unsectioned))
    console.print(table)


@story_section.command("show")
@click.argument("key")
@click.option("--project", "-p", required=True, help="Project slug")
@_JSON
@click.pass_context
def section_show(ctx: click.Context, key: str, project: str, as_json: bool) -> None:
    """Show a product module: boundaries, spec document, stories and support tasks."""
    from cod_doc.services import story_service, task_service
    from cod_doc.services.serializers import story_section_to_dict
    from cod_doc.services.story_lookup import story_id_for_task

    with _section_session(project, ctx) as (session, project_id):
        section = story_service.get_section(session, project_id, key) if key else None
        if section is None:
            raise story_service.SectionNotFoundError(key)
        story_ids = [
            s.story_id
            for s in story_service.list_for_project(session, project_id)
            if s.section_id == section.row_id
        ]
        support = [
            {"task_id": t.task_id, "status": t.status.value, "title": t.title}
            for t in task_service.list_for_project(session, project_id, module=key)
            if story_id_for_task(session, project_id=project_id, task_id=t.task_id) is None
        ]
    row = {**story_section_to_dict(section), "story_ids": story_ids}
    if as_json:
        _emit({**row, "support_tasks": support})
        return
    _echo_section({**row, "story_ids": ", ".join(story_ids) or None})
    for t in support:
        click.echo(f"support task: {t['task_id']} [{t['status']}] {printable(t['title'])}")


@story_section.command("update")
@click.argument("key")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--title", default=None)
@click.option("--responsibility", default=None, help="What the module is responsible for")
@click.option("--out-of-scope", default=None, help="What it is explicitly not responsible for")
@click.option("--spec-doc", default=None, help="doc_key of the document with current behaviour")
@click.option("--author", default="cli", show_default=True)
@_REASON
@_JSON
@click.pass_context
def section_update(
    ctx: click.Context,
    key: str,
    project: str,
    title: str | None,
    responsibility: str | None,
    out_of_scope: str | None,
    spec_doc: str | None,
    author: str,
    reason: str | None,
    as_json: bool,
) -> None:
    """Update title and boundaries of module KEY. Omitted = unchanged, "" = clear."""
    from cod_doc.services import story_service
    from cod_doc.services.serializers import story_section_to_dict

    with _section_session(project, ctx) as (session, project_id):
        section = story_service.update_section(
            session,
            project_id=project_id,
            key=key,
            title=... if title is None else title,
            responsibility=... if responsibility is None else responsibility,
            out_of_scope=... if out_of_scope is None else out_of_scope,
            spec_doc_key=... if spec_doc is None else spec_doc,
            author=author,
            reason=reason,
        )
    (_emit if as_json else _echo_section)(story_section_to_dict(section))


@story_section.command("merge")
@click.argument("source_key")
@click.argument("target_key")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--author", default="cli", show_default=True)
@_REASON
@_JSON
@click.pass_context
def section_merge(
    ctx: click.Context,
    source_key: str,
    target_key: str,
    project: str,
    author: str,
    reason: str | None,
    as_json: bool,
) -> None:
    """Move stories and stream tasks of SOURCE_KEY to TARGET_KEY, then delete SOURCE_KEY.

    Target boundaries stay as they are; the deleted module's ones are printed.
    """
    from cod_doc.services import story_service
    from cod_doc.services.serializers import story_section_to_dict

    with _section_session(project, ctx) as (session, project_id):
        merged = story_service.merge_sections(
            session,
            project_id=project_id,
            source_key=source_key,
            target_key=target_key,
            author=author,
            reason=reason,
        )
    source = story_section_to_dict(merged.source)
    if as_json:
        _emit(
            {
                "target": story_section_to_dict(merged.target),
                "source": source,
                "moved_story_ids": merged.moved_story_ids,
            }
        )
        return
    click.echo(f"merged {source_key} → {target_key}: {len(merged.moved_story_ids)} stories")
    click.echo("deleted module:")
    _echo_section(source)


@story_section.command("delete")
@click.argument("key")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--author", default="cli", show_default=True)
@_REASON
@_JSON
@click.pass_context
def section_delete(
    ctx: click.Context, key: str, project: str, author: str, reason: str | None, as_json: bool
) -> None:
    """Delete an empty module KEY; one that holds stories or tasks is refused (see merge)."""
    from cod_doc.services import story_service
    from cod_doc.services.serializers import story_section_to_dict

    with _section_session(project, ctx) as (session, project_id):
        section = story_service.delete_section(
            session, project_id=project_id, key=key, author=author, reason=reason
        )
    if as_json:
        _emit({"deleted": story_section_to_dict(section)})
    else:
        click.echo(f"deleted {section.key}")


@story.command("set-section")
@click.argument("story_id")
@click.argument("key", required=False)
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--clear", is_flag=True, help="Detach the story from its section")
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None)
@click.pass_context
def story_set_section(
    ctx: click.Context,
    story_id: str,
    key: str | None,
    project: str,
    clear: bool,
    author: str,
    reason: str | None,
) -> None:
    """Assign STORY_ID to section KEY (or --clear to detach).

    The story's tasks in the `stream` plan follow it; detaching leaves them.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import story_service
    from cod_doc.services.story_service import SectionNotFoundError, StoryNotFoundError

    if clear and key is not None:
        # Молча проигнорировать KEY нельзя: намерение противоречиво, и тихая
        # отвязка вместо привязки — не то, чего ждал набравший обе формы.
        console.print(f"[red]--clear конфликтует с KEY '{key}'. Оставь что-то одно.[/red]")
        sys.exit(1)
    if clear:
        key = None
    elif key is None:
        console.print("[red]Pass a section KEY or use --clear.[/red]")
        sys.exit(1)

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    try:
        with transactional(sf) as session:
            section = story_service.assign_section(
                session,
                project_id=_require_project_id(session, project),
                story_id=story_id,
                key=key,
                author=author,
                reason=reason,
            )
    except StoryNotFoundError:
        console.print(f"[red]Story '{story_id}' not found.[/red]")
        sys.exit(1)
    except SectionNotFoundError:
        console.print(
            f"[red]Section '{key}' not found in {project}. "
            f"Create it first: cod-doc story section add {key} '<Title>' -p {project}[/red]"
        )
        sys.exit(1)

    if section is None:
        console.print(f"[green]✅ {story_id} detached from its section[/green]")
    else:
        console.print(
            f"[green]✅ {story_id} → [bold]{section.key}[/bold] «{section.title}»[/green]"
        )
