"""CLI: `cod-doc release` — что и когда выкатили (RFC 43 §8.5, COR-054).

Зеркало MCP-тулов `release_list` / `release_record` / `release_delete`;
`--json` — та же форма. Импорты infra/services — в телах команд (ADO-179).
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime
from typing import TYPE_CHECKING

import click

from cod_doc.cli._common import require_project_id_click

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.release_service import ReleasePayload

_PROJECT = click.option("--project", "-p", required=True, help="Project slug")
_AUTHOR = click.option("--author", default="cli", show_default=True)
_JSON = click.option("--json", "as_json", is_flag=True, help="Machine-readable output")


@contextmanager
def _session(project: str, ctx: click.Context) -> Iterator[tuple[Session, ProjectId]]:
    from cod_doc.infra.db import db_for_entry, transactional
    from cod_doc.services.release_service import ReleaseError, ReleaseNotFoundError

    entry = ctx.obj["config"].get_project(project)
    if not entry:
        raise click.ClickException(f"Project not found: {project}")
    factory, engine = db_for_entry(entry)
    try:
        with transactional(factory) as session:
            yield session, require_project_id_click(session, project)
    except (ReleaseError, ReleaseNotFoundError) as exc:
        raise click.ClickException(str(exc)) from None
    finally:
        engine.dispose()


def _line(release: ReleasePayload) -> str:
    when = datetime.fromisoformat(release["released_at"]).strftime("%Y-%m-%d %H:%M")
    summary = f"  {release['summary']}" if release["summary"] else ""
    ships = f"  [{', '.join(release['ships'])}]" if release["ships"] else ""
    return f"{when}  {release['version']}{summary}{ships}"


@click.group()
def release() -> None:
    """Релизы: версия, дата выкатки, состав."""


@release.command("list")
@click.option("--limit", type=int, default=50, show_default=True)
@_PROJECT
@_JSON
@click.pass_context
def release_list(ctx: click.Context, limit: int, project: str, as_json: bool) -> None:
    """Релизы от последнего к первому."""
    from cod_doc.services import release_service

    with _session(project, ctx) as (session, pid):
        rows = release_service.list_for_project(session, pid, limit=limit)
    if as_json:
        click.echo(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    for row in rows:
        click.echo(_line(row))


@release.command("record")
@click.argument("version")
@click.option(
    "--at", "released_at", required=True, help="Когда выкатили, ISO-8601 (без зоны — UTC)"
)
@click.option("--summary", default=None, help="Одной строкой; пустая — стереть")
@click.option("--url", default=None, help="Описание релиза")
@click.option(
    "--ships", multiple=True, help="Задача или история: COR-013, story:US-064 (повторяемая)"
)
@click.option("--clear-ships", is_flag=True, help="Стереть состав")
@_PROJECT
@_AUTHOR
@_JSON
@click.pass_context
def release_record(
    ctx: click.Context,
    version: str,
    released_at: str,
    summary: str | None,
    url: str | None,
    ships: tuple[str, ...],
    clear_ships: bool,
    project: str,
    author: str,
    as_json: bool,
) -> None:
    """Записать выкатку VERSION; повтор той же версии обновляет запись.

    Без --ships состав не меняется, с --ships он задаётся целиком.
    """
    from cod_doc.services import release_service

    if ships and clear_ships:
        raise click.UsageError("--ships и --clear-ships вместе не имеют смысла")
    try:
        at = datetime.fromisoformat(released_at)
    except ValueError as exc:
        raise click.BadParameter(str(exc), param_hint="--at") from None
    with _session(project, ctx) as (session, pid):
        row = release_service.record(
            session,
            project_id=pid,
            version=version,
            released_at=at,
            summary=summary,
            url=url,
            ships=list(ships) if ships or clear_ships else None,
            author=author,
        )
    click.echo(json.dumps(row, ensure_ascii=False, indent=2) if as_json else _line(row))


@release.command("delete")
@click.argument("version")
@_PROJECT
@_AUTHOR
@click.pass_context
def release_delete(ctx: click.Context, version: str, project: str, author: str) -> None:
    """Удалить ошибочную запись о релизе; задачи и истории остаются."""
    from cod_doc.services import release_service

    with _session(project, ctx) as (session, pid):
        release_service.delete(session, project_id=pid, version=version, author=author)
    click.echo(f"release {version} deleted")
