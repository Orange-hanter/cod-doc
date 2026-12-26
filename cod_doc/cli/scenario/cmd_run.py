"""`scenario run` — a human walks a story's scenarios and records what they saw (COR-046)."""

from __future__ import annotations

import json
import sys
from contextlib import contextmanager
from typing import TYPE_CHECKING, Literal

import click
from rich.markup import escape
from rich.table import Table

from ._common import VERDICT_CHOICES, _make_session, _project_root, _require_project_id, console
from ._group import scenario

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session

    from cod_doc.config import Config
    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.story_verification_service import Run, RunResultPayload

_AUTHOR = click.option("--author", required=True, help="human:<name> — only a person records")
_PROJECT = click.option("--project", "-p", required=True, help="Project slug")


@contextmanager
def _in_project(ctx: click.Context, project: str) -> Iterator[tuple[Session, ProjectId]]:
    """Транзакция в проекте; ожидаемый отказ сервиса — красная строка и код 1."""
    from cod_doc.infra.db import transactional
    from cod_doc.services.human_decision import HumanDecisionError
    from cod_doc.services.scenario_run_service import ScenarioRunError
    from cod_doc.services.story_verification_service import StoryNotFoundError

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)
    try:
        with transactional(sf) as session:
            yield session, _require_project_id(session, project)
    except (HumanDecisionError, ScenarioRunError, StoryNotFoundError) as exc:
        console.print(str(exc), style="red", markup=False)
        sys.exit(1)


@scenario.group("run")
def scenario_run() -> None:
    """Walk a story's scenarios by hand and record what you saw.

    This is not test evidence: `structure scenarios` reads that.
    """


def _version_tags(ctx: click.Context, project: str) -> list[str]:
    from cod_doc.services import release_tags

    cfg: Config = ctx.obj["config"]
    return release_tags.version_tags(_project_root(project, cfg), cfg.project_repo_url(project))


@scenario_run.command("versions")
@_PROJECT
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def run_versions(ctx: click.Context, project: str, as_json: bool) -> None:
    """Version tags of the project's repository, newest first."""
    tags = _version_tags(ctx, project)
    if as_json:
        click.echo(json.dumps(tags, ensure_ascii=False))
        return
    click.echo("\n".join(tags) or "No version tags found.")


@scenario_run.command("start")
@click.argument("story_id")
@_PROJECT
@click.option("--app-version", default=None, help="What you are checking; default: the newest tag")
@_AUTHOR
@click.pass_context
def run_start(
    ctx: click.Context, story_id: str, project: str, app_version: str | None, author: str
) -> None:
    """Start a run, or continue your open one on the same version."""
    from cod_doc.services import scenario_run_service

    if app_version is None:
        app_version = next(iter(_version_tags(ctx, project)), None)
        if app_version is None:
            raise click.UsageError("No version tags found, pass --app-version")
    with _in_project(ctx, project) as (session, project_id):
        run = scenario_run_service.start(
            session,
            project_id=project_id,
            story_id=story_id,
            author=author,
            app_version=app_version,
        )
    _print_run(story_id, run)


@scenario_run.command("mark")
@click.argument("story_id")
@click.argument("scenario_id")
@_PROJECT
@click.option("--verdict", required=True, type=click.Choice(VERDICT_CHOICES))
@click.option("--seen", default=None, help="What you saw; required for failed")
@_AUTHOR
@click.pass_context
def run_mark(
    ctx: click.Context,
    story_id: str,
    scenario_id: str,
    project: str,
    verdict: str,
    seen: str | None,
    author: str,
) -> None:
    """Record one scenario in your open run; marking it again replaces the mark."""
    from cod_doc.domain.entities import ScenarioRunVerdict
    from cod_doc.services import scenario_run_service

    with _in_project(ctx, project) as (session, project_id):
        run = scenario_run_service.record(
            session,
            project_id=project_id,
            story_id=story_id,
            scenario_id=scenario_id,
            verdict=ScenarioRunVerdict(verdict),
            seen=seen,
            author=author,
        )
    _print_run(story_id, run)


@scenario_run.command("finish")
@click.argument("story_id")
@_PROJECT
@_AUTHOR
@click.pass_context
def run_finish(ctx: click.Context, story_id: str, project: str, author: str) -> None:
    """Finish your open run; a finished run never changes."""
    from cod_doc.services import scenario_run_service

    with _in_project(ctx, project) as (session, project_id):
        run = scenario_run_service.finish(
            session, project_id=project_id, story_id=story_id, author=author
        )
    _print_run(story_id, run)


@scenario_run.command("show")
@click.argument("story_id")
@_PROJECT
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
@click.pass_context
def run_show(ctx: click.Context, story_id: str, project: str, as_json: bool) -> None:
    """How far the story is verified, and every run of it."""
    from cod_doc.services import story_verification_service as verification

    with _in_project(ctx, project) as (session, project_id):
        data = verification.verification_to_dict(
            verification.get(session, project_id=project_id, story_id=story_id),
            verification.runs(session, project_id=project_id, story_id=story_id),
        )
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False))
        return
    table = Table(title=f"{story_id}: {'verified' if data['verified'] else 'not verified'}")
    for column in ("Scenario", "Criteria", "Confirmed", "Last result", "Seen"):
        table.add_column(column)
    for s in data["scenarios"]:
        last = s["last_result"]
        table.add_row(
            escape(f"{s['scenario_id']} {s['title']}"),
            ", ".join(f"#{p}" for p in s["criteria"]) or "story",
            "yes" if s["confirmed"] else "no",
            _verdict(last),
            escape((last["seen"] if last else None) or ""),
        )
    console.print(table)
    if data["criteria_without_scenario"]:
        missing = ", ".join(f"#{p}" for p in data["criteria_without_scenario"])
        console.print(f"[yellow]Criteria without a scenario: {missing}[/yellow]")
    for r in data["runs"]:
        state = f"finished {r['finished_at']}" if r["finished_at"] else "open"
        marks = ", ".join(f"{x['scenario_id']} {x['verdict']}" for x in r["results"]) or "no marks"
        console.print(
            f"{r['started_at']} {r['started_by']} on {r['app_version']}, {state}: {marks}",
            markup=False,
        )


@scenario_run.command("pending")
@_PROJECT
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
@click.pass_context
def run_pending(ctx: click.Context, project: str, as_json: bool) -> None:
    """Stories nobody has verified yet, in module order (drafts and deferred left out)."""
    from cod_doc.services import story_verification_service as verification

    with _in_project(ctx, project) as (session, project_id):
        rows = [
            verification.summary_to_dict(v)
            for v in verification.unverified(session, project_id=project_id)
        ]
    if as_json:
        click.echo(json.dumps(rows, ensure_ascii=False))
        return
    table = Table(title=f"Not verified — {project}: {len(rows)}")
    counters: tuple[
        Literal["scenarios", "confirmed", "passed", "failed", "outdated", "unchecked"], ...
    ] = ("scenarios", "confirmed", "passed", "failed", "outdated", "unchecked")
    for column in ("module", "story_id", "status", *counters, "uncovered"):
        table.add_column(column)
    for r in rows:
        table.add_row(
            escape(r["module"] or "—"),
            r["story_id"],
            r["status"],
            *(str(r[c]) for c in counters),
            str(len(r["criteria_without_scenario"])),
        )
    console.print(table)


def _verdict(last: RunResultPayload | None) -> str:
    if last is None:
        return "—"
    return f"{last['verdict']} (older text)" if last["outdated"] else str(last["verdict"])


def _print_run(story_id: str, run: Run) -> None:
    state = "finished" if run.finished_at else "open"
    console.print(f"{story_id}: run on {run.app_version}, {state}", markup=False)
    for r in run.results:
        console.print(f"  {r.scenario_id} {r.verdict.value} {r.seen or ''}".rstrip(), markup=False)
