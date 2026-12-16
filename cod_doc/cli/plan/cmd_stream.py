"""`plan stream ensure` — потоковый план и секция модуля в нём (IDE-009)."""

from __future__ import annotations

from typing import TYPE_CHECKING

import click

from cod_doc.cli._common import printable

from ._common import _guard, _make_session, _project_id
from ._group import plan

if TYPE_CHECKING:
    from cod_doc.config import Config


@plan.group("stream")
def plan_stream() -> None:
    """Потоковый план `stream`: работы без RFC, секция на продуктовый модуль."""


@plan_stream.command("ensure")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--module", default=None, help="Ключ модуля — завести и его секцию")
@click.option("--author", default="cli", show_default=True, help="Автор ревизии")
@click.pass_context
def stream_ensure(ctx: click.Context, project: str, module: str | None, author: str) -> None:
    """Завести план `stream`, а с --module — и секцию модуля. Повтор ничего не пишет."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import plan_service

    cfg: Config = ctx.obj["config"]
    with _guard(), transactional(_make_session(project, cfg)) as session:
        pid = _project_id(session, project)
        if module is None:
            line = plan_service.ensure_stream_plan(session, project_id=pid, author=author).scope
        else:
            section = plan_service.ensure_module_section(
                session, project_id=pid, module_key=module, author=author
            )
            line = f"stream:{section.letter} {section.title}"
    click.echo(printable(line))
