"""CLI: `cod-doc persona` — справочник ролей проекта (RFC 42 §3.4, PER-005).

Зеркало MCP-тулов `persona_list` / `persona_get` / `persona_create` /
`persona_update` / `persona_merge` / `persona_delete`; `--json` — та же форма
(`services.serializers.persona_to_dict`). Импорты infra/services — в телах
команд (`tests/cli/test_cli_startup_is_light.py`).
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import TYPE_CHECKING

import click

from cod_doc.cli._common import require_project_id_click

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.serializers import (
        PersonaCountPayload,
        PersonaDeletedPayload,
        PersonaPayload,
    )

_PROJECT = click.option("--project", "-p", required=True, help="Project slug")
_AUTHOR = click.option("--author", default="cli", show_default=True)
_JSON = click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
_KINDS = ["human", "internal", "system", "everyone"]


@contextmanager
def _session(project: str, ctx: click.Context) -> Iterator[tuple[Session, ProjectId]]:
    """Транзакция проекта; ошибка роли — одно сообщение и код 1, без traceback."""
    from cod_doc.infra.db import db_for_entry, transactional
    from cod_doc.services.persona_errors import PersonaError, PersonaNotFoundError

    entry = ctx.obj["config"].get_project(project)
    if not entry:
        raise click.ClickException(f"Project not found: {project}")
    factory, _engine = db_for_entry(entry)
    try:
        with transactional(factory) as session:
            yield session, require_project_id_click(session, project)
    except (PersonaError, PersonaNotFoundError) as exc:
        raise click.ClickException(str(exc)) from None


def _emit(
    payload: PersonaPayload | Sequence[PersonaCountPayload] | PersonaDeletedPayload,
) -> None:
    """``--json`` идёт через click.echo: rich перенёс бы и разметил значения (ADO-176)."""
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


def _line(p: PersonaPayload, stories: int | None = None) -> str:
    aliases = f" [{', '.join(p['aliases'])}]" if p["aliases"] else ""
    count = "" if stories is None else f" — {stories} stories"
    return f"{p['key']}  {p['title']} ({p['kind']}){aliases}{count}"


@click.group()
def persona() -> None:
    """Справочник ролей: исполнители и адресаты историй."""


def _list(ctx: click.Context, project: str) -> list[PersonaCountPayload]:
    from cod_doc.services import persona_service
    from cod_doc.services.serializers import persona_to_dict

    with _session(project, ctx) as (session, pid):
        return [
            {**persona_to_dict(r.persona), "story_count": r.story_count}
            for r in persona_service.list_for_project(session, pid)
        ]


@persona.command("list")
@_PROJECT
@_JSON
@click.pass_context
def persona_list(ctx: click.Context, project: str, as_json: bool) -> None:
    """Роли проекта по названию с числом историй."""
    rows = _list(ctx, project)
    if as_json:
        _emit(rows)
        return
    for row in rows:
        click.echo(_line(row, row["story_count"]))


@persona.command("show")
@click.argument("key")
@_PROJECT
@_JSON
@click.pass_context
def persona_show(ctx: click.Context, key: str, project: str, as_json: bool) -> None:
    """Роль KEY: название, вид, алиасы, описание, число историй."""
    row = next((r for r in _list(ctx, project) if r["key"] == key), None)
    if row is None:
        raise click.ClickException(f"роль {key!r} не найдена")
    if as_json:
        _emit(row)
        return
    click.echo(_line(row, row["story_count"]))
    if row["description"]:
        click.echo(row["description"])


@persona.command("create")
@click.argument("key")
@click.option("--title", required=True)
@click.option("--kind", type=click.Choice(_KINDS), default="human", show_default=True)
@click.option("--alias", "aliases", multiple=True, help="Другое написание (повторяемая)")
@click.option("--description", default=None)
@_PROJECT
@_AUTHOR
@_JSON
@click.pass_context
def persona_create(
    ctx: click.Context,
    key: str,
    title: str,
    kind: str,
    aliases: tuple[str, ...],
    description: str | None,
    project: str,
    author: str,
    as_json: bool,
) -> None:
    """Завести роль KEY ([a-z0-9-])."""
    from cod_doc.services import persona_service
    from cod_doc.services.serializers import persona_to_dict

    with _session(project, ctx) as (session, pid):
        row = persona_to_dict(
            persona_service.create(
                session,
                project_id=pid,
                key=key,
                title=title,
                kind=kind,
                aliases=aliases,
                description=description,
                author=author,
            )
        )
    if as_json:
        _emit(row)
    else:
        click.echo(f"created {_line(row)}")


@persona.command("update")
@click.argument("key")
@click.option("--title", default=None)
@click.option("--kind", type=click.Choice(_KINDS), default=None)
@click.option("--alias", "aliases", multiple=True, help="Заменяет список алиасов (повторяемая)")
@click.option("--description", default=None, help='"" стирает описание')
@_PROJECT
@_AUTHOR
@_JSON
@click.pass_context
def persona_update(
    ctx: click.Context,
    key: str,
    title: str | None,
    kind: str | None,
    aliases: tuple[str, ...],
    description: str | None,
    project: str,
    author: str,
    as_json: bool,
) -> None:
    """Поменять переданные поля роли KEY."""
    from cod_doc.services import persona_service
    from cod_doc.services.serializers import persona_to_dict

    with _session(project, ctx) as (session, pid):
        row = persona_to_dict(
            persona_service.update(
                session,
                project_id=pid,
                key=key,
                title=title,
                kind=kind,
                aliases=aliases or None,
                description=description,
                author=author,
            )
        )
    if as_json:
        _emit(row)
    else:
        click.echo(f"updated {_line(row)}")


@persona.command("merge")
@click.argument("src")
@click.argument("dst")
@_PROJECT
@_AUTHOR
@_JSON
@click.pass_context
def persona_merge(
    ctx: click.Context, src: str, dst: str, project: str, author: str, as_json: bool
) -> None:
    """Слить роль SRC в DST: рёбра и имена SRC переходят к DST, SRC удаляется."""
    from cod_doc.services import persona_service
    from cod_doc.services.serializers import persona_to_dict

    with _session(project, ctx) as (session, pid):
        row = persona_to_dict(
            persona_service.merge(session, project_id=pid, src_key=src, dst_key=dst, author=author)
        )
    if as_json:
        _emit(row)
    else:
        click.echo(f"merged {src} → {_line(row)}")


@persona.command("delete")
@click.argument("key")
@_PROJECT
@_AUTHOR
@_JSON
@click.pass_context
def persona_delete(ctx: click.Context, key: str, project: str, author: str, as_json: bool) -> None:
    """Удалить роль KEY без рёбер; роль с историями сливают (merge)."""
    from cod_doc.services import persona_service

    with _session(project, ctx) as (session, pid):
        persona_service.delete(session, project_id=pid, key=key, author=author)
    if as_json:
        _emit({"key": key, "deleted": True})
    else:
        click.echo(f"deleted {key}")
