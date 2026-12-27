"""CLI: `cod-doc milestone` — вехи проекта (RFC 43 §8.7, COR-040).

Зеркало MCP-тулов `milestone_list` / `milestone_create` / `milestone_update` /
`milestone_delete`; `--json` — та же форма. Импорты infra/services — в телах
команд (ADO-179).
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import TYPE_CHECKING

import click

from cod_doc.cli._common import require_project_id_click
from cod_doc.domain.entities import MilestoneHorizon

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.milestone_service import MilestonePayload

_PROJECT = click.option("--project", "-p", required=True, help="Project slug")
_AUTHOR = click.option("--author", default="cli", show_default=True)
_JSON = click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
_HORIZON = click.Choice([h.value for h in MilestoneHorizon])
_ITEM_HELP = "US-001 или plan_section:<план>#<буква> (повторяемая)"


@contextmanager
def _session(project: str, ctx: click.Context) -> Iterator[tuple[Session, ProjectId]]:
    from cod_doc.infra.db import db_for_entry, transactional
    from cod_doc.services.milestone_service import MilestoneError, MilestoneNotFoundError

    entry = ctx.obj["config"].get_project(project)
    if not entry:
        raise click.ClickException(f"Project not found: {project}")
    factory, engine = db_for_entry(entry)
    try:
        with transactional(factory) as session:
            yield session, require_project_id_click(session, project)
    except (MilestoneError, MilestoneNotFoundError) as exc:
        raise click.ClickException(str(exc)) from None
    finally:
        engine.dispose()


def _print(row: MilestonePayload) -> None:
    state = "достигнута" if row["reached"] else f"{row['done']} из {row['total']}"
    if row["reached_at"]:
        state += f" {row['reached_at'][:10]}"
    click.echo(f"{row['horizon']:<6} {row['key']}  {row['title']} — {state}")
    for item in row["items"]:
        mark = "x" if item["done"] else " "
        note = "" if item["required"] else " (не обязательно)"
        click.echo(f"    [{mark}] {item['ref']} {item['title']}{note}")


@click.group()
def milestone() -> None:
    """Вехи: результат, горизонт, обязательные истории. Дат нет."""


@milestone.command("list")
@_PROJECT
@_JSON
@click.pass_context
def milestone_list(ctx: click.Context, project: str, as_json: bool) -> None:
    """Вехи по горизонтам с составом и состоянием."""
    from cod_doc.services import milestone_service

    with _session(project, ctx) as (session, pid):
        rows = milestone_service.list_for_project(session, pid)
    if as_json:
        click.echo(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    for row in rows:
        _print(row)


@milestone.command("create")
@click.argument("key")
@click.option("--title", required=True, help="Результат, а не работа")
@click.option("--horizon", type=_HORIZON, required=True)
@click.option("--description", default=None)
@click.option("--required", multiple=True, help=f"Обязательное: {_ITEM_HELP}")
@click.option("--optional", multiple=True, help=f"Войдёт, если успеет: {_ITEM_HELP}")
@_PROJECT
@_AUTHOR
@_JSON
@click.pass_context
def milestone_create(
    ctx: click.Context,
    key: str,
    title: str,
    horizon: str,
    description: str | None,
    required: tuple[str, ...],
    optional: tuple[str, ...],
    project: str,
    author: str,
    as_json: bool,
) -> None:
    """Завести веху KEY ([a-z0-9-])."""
    from cod_doc.services import milestone_service

    with _session(project, ctx) as (session, pid):
        row = milestone_service.create(
            session,
            project_id=pid,
            key=key,
            title=title,
            horizon=MilestoneHorizon(horizon),
            description=description,
            required=required,
            optional=optional,
            author=author,
        )
    if as_json:
        click.echo(json.dumps(row, ensure_ascii=False, indent=2))
        return
    _print(row)


@milestone.command("update")
@click.argument("key")
@click.option("--title", default=None)
@click.option("--horizon", type=_HORIZON, default=None)
@click.option("--description", default=None, help="Пустая строка — стереть")
@click.option("--required", multiple=True, help=f"Обязательное целиком: {_ITEM_HELP}")
@click.option("--optional", multiple=True, help=f"Необязательное целиком: {_ITEM_HELP}")
@click.option("--clear-required", is_flag=True)
@click.option("--clear-optional", is_flag=True)
@_PROJECT
@_AUTHOR
@_JSON
@click.pass_context
def milestone_update(
    ctx: click.Context,
    key: str,
    title: str | None,
    horizon: str | None,
    description: str | None,
    required: tuple[str, ...],
    optional: tuple[str, ...],
    clear_required: bool,
    clear_optional: bool,
    project: str,
    author: str,
    as_json: bool,
) -> None:
    """Поправить веху KEY; неназванное не меняется."""
    from cod_doc.services import milestone_service

    if (required and clear_required) or (optional and clear_optional):
        raise click.UsageError("набор либо задаётся, либо стирается")
    with _session(project, ctx) as (session, pid):
        row = milestone_service.update(
            session,
            project_id=pid,
            key=key,
            title=title,
            horizon=MilestoneHorizon(horizon) if horizon else None,
            description=description,
            required=required if required or clear_required else None,
            optional=optional if optional or clear_optional else None,
            author=author,
        )
    if as_json:
        click.echo(json.dumps(row, ensure_ascii=False, indent=2))
        return
    _print(row)


@milestone.command("delete")
@click.argument("key")
@_PROJECT
@_AUTHOR
@click.pass_context
def milestone_delete(ctx: click.Context, key: str, project: str, author: str) -> None:
    """Удалить веху; истории и секции остаются."""
    from cod_doc.services import milestone_service

    with _session(project, ctx) as (session, pid):
        milestone_service.delete(session, project_id=pid, key=key, author=author)
    click.echo(f"milestone {key} deleted")
