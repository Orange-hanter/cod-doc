"""`scenario confirm` — a human stands behind the scenario's current text."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

import click

from ._common import _make_session, _require_project_id, console
from ._group import scenario

if TYPE_CHECKING:
    from cod_doc.config import Config


@scenario.command("confirm")
@click.argument("scenario_id")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--author", required=True, help="human:<name> — only a person confirms")
@click.option("--reason", default=None)
@click.pass_context
def scenario_confirm(
    ctx: click.Context, scenario_id: str, project: str, author: str, reason: str | None
) -> None:
    """Confirm the scenario's text; a later edit returns it to draft."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import scenario_service
    from cod_doc.services.human_decision import HumanDecisionError
    from cod_doc.services.scenario_service import (
        ScenarioConfirmationError,
        ScenarioNotFoundError,
    )

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)
    try:
        with transactional(sf) as session:
            confirmed = scenario_service.confirm(
                session,
                project_id=_require_project_id(session, project),
                scenario_id=scenario_id,
                author=author,
                reason=reason,
            )
    except ScenarioNotFoundError:
        console.print(f"[red]Scenario '{scenario_id}' not found.[/red]")
        sys.exit(1)
    except (HumanDecisionError, ScenarioConfirmationError) as exc:
        console.print(str(exc), style="red", markup=False)
        sys.exit(1)
    # author — чужой текст: разметка rich в нём сломала бы вывод уже после записи.
    message = f"✅ {confirmed.scenario_id} confirmed by {confirmed.confirmed_by}"
    console.print(message, style="green", markup=False)
