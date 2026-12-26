"""`cod-doc queue` — единая очередь работ: истории, планы RFC, поддержка (COR-033).

Зеркало MCP ``queue_list`` / ``queue_move``. Импорты ``infra``/``services`` — в теле
команд (ADO-179), ``--json`` — через ``click.echo`` (ADO-176).
"""

from __future__ import annotations

import json as _json
from contextlib import contextmanager
from typing import TYPE_CHECKING

import click
from rich.console import Console
from rich.table import Table
from rich.text import Text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

console = Console()

_KINDS = {"story": "история", "plan": "RFC", "task": "поддержка"}


@contextmanager
def _open(ctx: click.Context, project: str) -> Iterator[tuple[Session, ProjectId]]:
    from cod_doc.cli._common import require_project_id_click
    from cod_doc.infra.db import db_for_entry, transactional

    entry = ctx.obj["config"].get_project(project)
    if entry is None:
        raise click.ClickException(f"Project not found: {project}")
    factory, engine = db_for_entry(entry)
    try:
        with transactional(factory) as session:
            yield session, require_project_id_click(session, project)
    finally:
        engine.dispose()


@click.group()
def queue() -> None:
    """Очередь работ: истории, планы RFC и задачи поддержки в одном порядке."""


@queue.command("list")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def queue_list(ctx: click.Context, project: str, as_json: bool) -> None:
    """Очередь по порядку: вид, модуль, состояние, открытые задачи."""
    from cod_doc.domain.entities import UserStoryStatus
    from cod_doc.services import queue_service
    from cod_doc.services.story_status_machine import STATUS_LABELS

    with _open(ctx, project) as (session, project_id):
        items = queue_service.items(session, project_id=project_id)
    if as_json:
        click.echo(
            _json.dumps([queue_service.item_to_payload(i) for i in items], ensure_ascii=False)
        )
        return
    table = Table(show_header=True, header_style="bold")
    for col in ("#", "Вид", "Место", "Модуль", "Состояние", "Открыто"):
        table.add_column(col)
    for item in items:
        status = (
            STATUS_LABELS[UserStoryStatus(item.status)] if item.kind == "story" else item.status
        )
        # Данные проекта — в Text: строку Table читает как rich-разметку.
        table.add_row(
            str(item.position),
            _KINDS[item.kind],
            Text(f"{item.ref} {item.title}"),
            Text(item.module or "—"),
            status + (" ⛔" if item.blocked else ""),
            f"{item.open_tasks}/{item.total_tasks}",
        )
    console.print(table)


@queue.command("move")
@click.argument("item")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--before", default=None, help="Поставить перед этим местом (вид:ref)")
@click.option("--after", default=None, help="Поставить после этого места (вид:ref)")
@click.option("--position", type=int, default=None, help="Поставить на позицию, с 1")
@click.option("--author", default="cli", show_default=True, help="Автор ревизии")
@click.option("--reason", default=None, help="Причина для ревизии")
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def queue_move(
    ctx: click.Context,
    item: str,
    project: str,
    before: str | None,
    after: str | None,
    position: int | None,
    author: str,
    reason: str | None,
    as_json: bool,
) -> None:
    """Переставить ITEM: story:US-014, plan:auth-2026 или task:WRK-007.

    Нужна ровно одна из опций --before / --after / --position.
    """
    from cod_doc.services import queue_service

    try:
        with _open(ctx, project) as (session, project_id):
            kind, ref = queue_service.parse_address(item)
            moved = queue_service.move(
                session,
                project_id=project_id,
                kind=kind,
                ref=ref,
                author=author,
                before=before,
                after=after,
                position=position,
                reason=reason,
            )
    except queue_service.QueueError as exc:
        raise click.ClickException(str(exc)) from None
    if as_json:
        click.echo(_json.dumps(queue_service.item_to_payload(moved), ensure_ascii=False))
        return
    console.print(f"✅ {item} — позиция {moved.position}", style="green", markup=False)


@queue.command("hints")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def queue_hints(ctx: click.Context, project: str, as_json: bool) -> None:
    """Задачи, которые стоит передать истории, стоящей в очереди раньше. Ничего не меняет."""
    from cod_doc.services import queue_service

    with _open(ctx, project) as (session, project_id):
        hints = queue_service.transfer_hints(session, project_id=project_id)
    if as_json:
        click.echo(
            _json.dumps([queue_service.hint_to_payload(h) for h in hints], ensure_ascii=False)
        )
        return
    for hint in hints:
        console.print(hint.text, markup=False)
    if not hints:
        console.print("Подсказок нет.")
