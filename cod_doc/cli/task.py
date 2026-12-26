"""CLI: task list/show/create/status/update/complete/remove-dep/add-dep."""

from __future__ import annotations

import json as _json
import sys
from typing import TYPE_CHECKING

import click
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from cod_doc.cli._common import printable
from cod_doc.cli._common import require_project_id as _require_project_id
from cod_doc.domain.entities import AFFECTS_FILES_MODES, AffectsFilesMode, TaskStatus, TaskType
from cod_doc.logging_config import get_logger

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.config import Config
    from cod_doc.services.serializers import TaskPayload
    from cod_doc.services.task_service import DependencyOp

console = Console()
log = get_logger("cli.task")

#: Оба написания каждого бакета — ключи рядом, а не вместо.
#: Легаси остаются: в ещё не мигрированной БД (до 0037) в колонке лежат они,
#: и подменить ключ значило бы уронить иконку в дефолтный глиф на старом
#: проекте вместо нового (ADO-156).
_STATUS_ICON = {
    "todo": "🟡",
    "pending": "🟡",
    "in_progress": "🔵",
    "in-progress": "🔵",
    "done": "🟢",
}

#: Единственный источник статусов для CLI (ADO-178).
#:
#: Раньше здесь стоял литерал из трёх значений, продублированный в двух
#: командах, и CLI не знал про `backlog`, `in_review`, `blocked`, `cancelled`
#: и канонический `todo` — при том что `cancelled` и `todo` в базе уже есть.
#:
#: Список берётся из `TaskStatus`, так что новое состояние появляется в CLI
#: само. Легаси-алиасы (`pending`, `in-progress`) входят в перечисление и
#: остаются принимаемыми — старые скрипты не ломаются.
#:
#: Допустимость самого ПЕРЕХОДА проверяет не Choice, а
#: `task_status_machine.validate_transition`: протокольное правило ADO-039
#: (`todo → in_progress` только через `task_checkout`) обходить через
#: расширение списка нельзя, и ошибка от машины состояний объясняет причину
#: лучше, чем «нет такого статуса».
_STATUS_VALUES = [s.value for s in TaskStatus]


def _make_session(project_name: str, cfg: Config) -> sessionmaker[Session]:
    from cod_doc.infra.db import db_for_entry

    entry = cfg.get_project(project_name)
    if not entry:
        console.print(f"[red]Project not found: {project_name}[/red]")
        sys.exit(1)
    factory, _engine = db_for_entry(entry)
    return factory


@click.group()
def task() -> None:
    """Manage tasks (create, status, complete, list)."""


# ──────────────────────────────────────────────────────────────────────────────
# task list
# ──────────────────────────────────────────────────────────────────────────────


@task.command("list")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option(
    "--status",
    "-s",
    "filter_status",
    default=None,
    type=click.Choice(_STATUS_VALUES),
    help=(
        "Filter by status. Легаси-написание и каноническое — один бакет: "
        "`-s pending` и `-s todo` дают одинаковый результат."
    ),
)
@click.option("--plan", "plan_scope", default=None, help="Scope плана (напр. 'cod-doc')")
@click.option(
    "--section",
    "section_letter",
    default=None,
    help="Буква секции внутри плана (требует --plan)",
)
@click.option(
    "--module", default=None, help="Ключ модуля: задачи его секции в потоковом плане `stream`"
)
@click.option(
    "--type",
    "task_type",
    default=None,
    type=click.Choice([t.value for t in TaskType]),
    help="Тип задачи",
)
@click.option(
    "--completed-since",
    default=None,
    help="Только закрытые не раньше даты, ISO-8601 (напр. 2026-09-16)",
)
@click.option(
    "--updated-since",
    default=None,
    help="Только обновлённые не раньше даты, ISO-8601 (напр. 2026-09-16)",
)
@click.option(
    "--has-commit/--no-commit",
    "has_commit",
    default=None,
    help="Только задачи с/без completed_commit (без флага фильтра нет)",
)
@click.option(
    "--limit",
    default=None,
    type=int,
    help="Максимум строк (по умолчанию — все)",
)
@click.option(
    "--offset",
    default=0,
    type=int,
    show_default=True,
    help="Пропустить первые N строк",
)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def task_list(
    ctx: click.Context,
    project: str,
    filter_status: str | None,
    plan_scope: str | None,
    section_letter: str | None,
    module: str | None,
    task_type: str | None,
    completed_since: str | None,
    updated_since: str | None,
    has_commit: bool | None,
    limit: int | None,
    offset: int,
    as_json: bool,
) -> None:
    """List tasks for a project.

    RFC 27 F7 — два сценария, ради которых раньше шли в прямой SQL:

    \b
    # закрытые за 10 дней задачи с commit sha
    cod-doc task list -p cod-doc -s done --completed-since 2026-09-16 --has-commit --json

    \b
    # открытые задачи секции C плана plan-x
    cod-doc task list -p cod-doc --plan plan-x --section C -s todo
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import task_service
    from cod_doc.services.serializers import task_to_dict

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)
    status_enum = TaskStatus(filter_status) if filter_status else None
    type_enum = TaskType(task_type) if task_type else None

    try:
        completed_dt = task_service.parse_since(completed_since) if completed_since else None
        updated_dt = task_service.parse_since(updated_since) if updated_since else None
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from None

    rows: list[TaskPayload] = []
    try:
        with transactional(sf) as session:
            project_id = _require_project_id(session, project)
            tasks = task_service.list_for_project(
                session,
                project_id,
                status=status_enum,
                type=type_enum,
                plan_scope=plan_scope,
                section_letter=section_letter,
                module=module,
                completed_since=completed_dt,
                updated_since=updated_dt,
                has_commit=has_commit,
                limit=limit,
                offset=offset,
            )
            if as_json:
                rows = [task_to_dict(t, session=session) for t in tasks]
    except ValueError as exc:
        # Неизвестный plan/section или --section без --plan: текст сервиса
        # объясняет причину лучше любого CLI-перевода.
        raise click.UsageError(str(exc)) from None

    if as_json:
        data = [
            {
                "task_id": r["task_id"],
                "title": r["title"],
                "status": r["status"],
                "type": r["type"],
                "priority": r["priority"],
                "plan_scope": r["plan_scope"],
                "section_letter": r["section_letter"],
                "module_key": r["module_key"],
                "completed_at": r["completed_at"],
                "completed_commit": r["completed_commit"],
            }
            for r in rows
        ]
        click.echo(_json.dumps(data, ensure_ascii=False, indent=2))
        return

    if not tasks:
        console.print("[dim]No tasks found.[/dim]")
        return

    table = Table(title=f"Tasks — {project}", show_header=True)
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Status", width=14)
    table.add_column("Priority", width=10)
    table.add_column("Type", width=10)
    table.add_column("Title")
    for t in tasks:
        icon = _STATUS_ICON.get(t.status.value, "⚪")
        table.add_row(
            t.task_id,
            f"{icon} {t.status.value}",
            t.priority.value,
            t.type.value,
            t.title,
        )
    console.print(table)


# ──────────────────────────────────────────────────────────────────────────────
# task show
# ──────────────────────────────────────────────────────────────────────────────


@task.command("show")
@click.argument("task_id")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def task_show(ctx: click.Context, task_id: str, project: str, as_json: bool) -> None:
    """Show details of a single task."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import task_service

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    with transactional(sf) as session:
        t = task_service.get(session, task_id, project_id=_require_project_id(session, project))

    if t is None:
        console.print(f"[red]Task '{task_id}' not found.[/red]")
        sys.exit(1)

    # CLO-030: провизорный ID, закреплённый push'ем, находится по алиасу.
    renamed = {"renamed_from": task_id, "renamed_to": t.task_id} if t.task_id != task_id else {}
    if as_json:
        click.echo(
            _json.dumps(
                {
                    "task_id": t.task_id,
                    **renamed,
                    "title": t.title,
                    "status": t.status.value,
                    "type": t.type.value,
                    "priority": t.priority.value,
                    "description": t.description,
                    "acceptance": t.acceptance,
                    "created": t.created.isoformat() if t.created else None,
                    "completed_at": t.completed_at.isoformat() if t.completed_at else None,
                    "completed_commit": t.completed_commit,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    icon = _STATUS_ICON.get(t.status.value, "⚪")
    console.rule(f"[bold cyan]{t.task_id}[/bold cyan]")
    if renamed:
        console.print(f"  [yellow]{task_id} переименовано в {t.task_id}[/yellow]")
    console.print(f"  Title:    {t.title}")
    console.print(f"  Status:   {icon} {t.status.value}")
    console.print(f"  Type:     {t.type.value}")
    console.print(f"  Priority: {t.priority.value}")
    if t.description:
        console.print(f"\n[bold]Description:[/bold]\n{t.description}")
    if t.acceptance:
        console.print(f"\n[bold]Acceptance:[/bold]\n{t.acceptance}")
    if t.completed_at:
        console.print(f"\n  Completed: {t.completed_at.isoformat()[:19]}")
    if t.completed_commit:
        console.print(f"  Commit:    {t.completed_commit}")


# ──────────────────────────────────────────────────────────────────────────────
# task create
# ──────────────────────────────────────────────────────────────────────────────


@task.command("create")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--plan", "plan_scope", default=None, help="Plan scope (e.g. 'cod-doc')")
@click.option(
    "--section", "section_letter", default=None, help="Section letter (e.g. 'A'); goes with --plan"
)
@click.option(
    "--story", "story_id", default=None, help="Story this task implements; its module is the root"
)
@click.option("--module", default=None, help="Product module key: support work without a story")
@click.option("--title", required=True, help="Task title")
@click.option(
    "--type",
    "task_type",
    required=True,
    type=click.Choice(["feature", "test", "bug", "refactor", "migration", "docs", "chore"]),
)
@click.option(
    "--priority",
    required=True,
    type=click.Choice(["critical", "high", "medium", "low"]),
)
@click.option(
    "--id",
    "task_id",
    default=None,
    help="Explicit task ID (e.g. COD-042). Without --id and --prefix the prefix "
    "comes from the plan's tasks, else from the plan scope",
)
@click.option(
    "--prefix",
    default=None,
    help="ID prefix for auto-numbering (e.g. COD). Without --id and --prefix the "
    "prefix comes from the plan's tasks, else from the plan scope",
)
@click.option("--description", default=None)
@click.option("--acceptance", default=None)
@click.option(
    "--addresses",
    multiple=True,
    help="Open question this task works on (Q-021); repeatable",
)
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None)
@click.pass_context
def task_create(
    ctx: click.Context,
    project: str,
    plan_scope: str | None,
    section_letter: str | None,
    story_id: str | None,
    module: str | None,
    title: str,
    task_type: str,
    priority: str,
    task_id: str | None,
    prefix: str | None,
    description: str | None,
    acceptance: str | None,
    addresses: tuple[str, ...],
    author: str,
    reason: str | None,
) -> None:
    """Create a task under a plan section, a story or a product module.

    Without --plan the task lands in the `stream` plan, in the section of the
    story's module or of --module.
    """
    from sqlalchemy.exc import IntegrityError

    from cod_doc.domain.entities import Priority, QuestionLinkKind, QuestionRelation, TaskType
    from cod_doc.infra.db import transactional
    from cod_doc.services import plan_service, question_service, task_service
    from cod_doc.services.question_service import QuestionNotFoundError
    from cod_doc.services.task_service import DuplicateTaskIdError
    from cod_doc.services.validation import ValidationError

    try:
        task_service.check_root(
            plan=plan_scope, section=section_letter, story_id=story_id, module=module
        )
    except task_service.TaskRootError as exc:
        raise click.UsageError(str(exc)) from None

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)
    plan_id: int | None = None
    section_id: int | None = None

    # Phase 1: resolve IDs (read-only — sys.exit here is safe, nothing to commit)
    with transactional(sf) as session:
        project_id = _require_project_id(session, project)
        if plan_scope is not None and section_letter is not None:
            plan = plan_service.get_by_scope(session, plan_scope, project_id=project_id)
            if plan is None or plan.row_id is None:
                console.print(
                    f"Plan '{printable(plan_scope)}' not found in project '{printable(project)}'.",
                    style="red",
                    markup=False,
                )
                sys.exit(1)
            section = plan_service.get_section_by_letter(
                session, plan.row_id, section_letter, project_id=project_id
            )
            if section is None or section.row_id is None:
                letters = ", ".join(
                    s.letter
                    for s in plan_service.list_sections(session, plan.row_id, project_id=project_id)
                )
                console.print(
                    f"[red]Section '{section_letter}' not found. Available: {letters}[/red]"
                )
                sys.exit(1)
            plan_id = plan.row_id
            section_id = section.row_id

    # Phase 2: write (separate transaction — no sys.exit inside this block)
    try:
        with transactional(sf) as session:
            t = task_service.create(
                session,
                project_id=project_id,
                plan_id=plan_id,
                section_id=section_id,
                title=title,
                type=TaskType(task_type),
                priority=Priority(priority),
                author=author,
                task_id=task_id,
                id_prefix=prefix,
                description=description,
                acceptance=acceptance,
                story_id=story_id,
                module=module,
                reason=reason,
            )
            for qid in addresses:
                question_service.link(
                    session,
                    project_id=project_id,
                    question_id=qid,
                    to_kind=QuestionLinkKind.TASK,
                    to_ref=t.task_id,
                    relation=QuestionRelation.ADDRESSED_BY,
                    author=author,
                )
    except QuestionNotFoundError as exc:
        console.print(f"[red]--addresses: question '{exc.args[0]}' not found.[/red]")
        sys.exit(1)
    except DuplicateTaskIdError as exc:
        console.print(
            f"[red]task_id {exc.task_id} уже занят; следующий свободный: {exc.next_free_id}[/red]"
        )
        sys.exit(1)
    except IntegrityError:
        # Не только гонка за task_id: проект или план могли удалить между
        # фазами, и тогда падает внешний ключ. Текст исключения несёт
        # SQL-выражение и параметры — наружу не отдаём.
        console.print(
            "[red]Конфликт целостности БД (занятый task_id или удалённый проект/план): "
            "задача не создана, повторите попытку.[/red]"
        )
        sys.exit(1)
    except ValidationError as exc:
        console.print(f"[red]Validation error: {exc}[/red]")
        sys.exit(1)
    except ValueError as exc:
        # Корень: нет истории или модуля, история без модуля, модули расходятся.
        raise click.ClickException(printable(str(exc))) from None

    console.print(f"[green]✅ Created task [bold]{t.task_id}[/bold]: {t.title}[/green]")


# ──────────────────────────────────────────────────────────────────────────────
# task status
# ──────────────────────────────────────────────────────────────────────────────


@task.command("status")
@click.argument("task_id")
@click.argument("new_status", metavar="STATUS", type=click.Choice(_STATUS_VALUES))
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None, help="Why; for 'blocked' — what must happen")
@click.option("--blocked-by", multiple=True, metavar="TASK_ID", help="Blocking task; repeatable")
@click.option("--waiting-for", default=None, help="Person or event the blocked task waits for")
@click.pass_context
def task_status(
    ctx: click.Context,
    task_id: str,
    new_status: str,
    project: str,
    author: str,
    reason: str | None,
    blocked_by: tuple[str, ...],
    waiting_for: str | None,
) -> None:
    """Update task status (does not validate deps; use 'complete' for done).

    'blocked' needs a cause: --blocked-by or --waiting-for, with --reason.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import task_service
    from cod_doc.services.task_service import TaskNotFoundError
    from cod_doc.services.task_status_machine import BlockReasonRequiredError

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    try:
        with transactional(sf) as session:
            t = task_service.update_status(
                session,
                project_id=_require_project_id(session, project),
                task_id=task_id,
                new_status=TaskStatus(new_status),
                author=author,
                reason=reason,
                blocked_by=blocked_by,
                waiting_for=waiting_for,
            )
    except TaskNotFoundError:
        console.print(f"[red]Task '{task_id}' not found.[/red]")
        sys.exit(1)
    except BlockReasonRequiredError as exc:
        console.print(str(exc), style="red", markup=False)
        base = f"  → cod-doc task status {task_id} blocked -p {project} --reason '…'"
        console.print(f"{base} --blocked-by ID", style="dim", markup=False)
        console.print(f"{base} --waiting-for '…'", style="dim", markup=False)
        sys.exit(1)
    except ValueError as exc:
        # ADO-039: todo→in_progress enforce'ится через checkout. Текст ошибки
        # приходит из сервиса и называет MCP-тул `task_checkout`; для того, кто
        # работает из терминала, дописываем реальную CLI-команду (ADO-157).
        console.print(f"[red]{exc}[/red]")
        if "task_checkout" in str(exc):
            console.print(f"[dim]  → cod-doc task checkout {task_id} -p {project}[/dim]")
        sys.exit(1)

    icon = _STATUS_ICON.get(t.status.value, "⚪")
    console.print(f"[green]{t.task_id}: {icon} {t.status.value}[/green]")


# ──────────────────────────────────────────────────────────────────────────────
# task update
# ──────────────────────────────────────────────────────────────────────────────


@task.command("estimate")
@click.argument("task_id")
@click.argument("person_hours", type=float, required=False)
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--clear", is_flag=True, default=False, help="Снять оценку")
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None, help="Причина для ревизии")
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def task_estimate(
    ctx: click.Context,
    task_id: str,
    person_hours: float | None,
    project: str,
    clear: bool,
    author: str,
    reason: str | None,
    as_json: bool,
) -> None:
    """Оценка задачи TASK_ID в человеко-часах (RFC 36, ROAD-009).

    Трудозатраты одного исполнителя — вес задачи на дорожной карте, не срок.
    Нужен ровно один из PERSON_HOURS и --clear.
    """
    import json as _json

    from cod_doc.infra.db import transactional
    from cod_doc.services import task_service
    from cod_doc.services.serializers import task_to_dict
    from cod_doc.services.task_service import TaskNotFoundError

    if (person_hours is None) == (not clear):
        raise click.UsageError("Pass exactly one of PERSON_HOURS and --clear.")
    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)
    try:
        with transactional(sf) as session:
            t = task_service.set_estimate(
                session,
                project_id=_require_project_id(session, project),
                task_id=task_id,
                person_hours=None if clear else person_hours,
                author=author,
                reason=reason,
            )
            payload = task_to_dict(t, session=session)
    except TaskNotFoundError:
        console.print(f"[red]Task '{escape(task_id)}' not found.[/red]")
        sys.exit(1)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)

    if as_json:
        click.echo(_json.dumps(payload, ensure_ascii=False))
        return
    value = payload["estimate_person_hours"]
    shown = "снята" if value is None else f"{value:g} чел·ч"
    console.print(f"[green]✅ {escape(task_id)}: оценка {shown}[/green]")


@task.command("update")
@click.argument("task_id")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--description", default=None, help="Новый текст description (пустая строка очищает)")
@click.option("--acceptance", default=None, help="Новый текст acceptance (пустая строка очищает)")
@click.option(
    "--priority",
    default=None,
    type=click.Choice(["critical", "high", "medium", "low"]),
    help="Новый приоритет",
)
@click.option(
    "--affects-file",
    "affects_files",
    multiple=True,
    type=click.Path(),
    metavar="PATH",
    help="Путь в affects_files, как есть (повторяемый); режим — --affects-mode",
)
@click.option(
    "--affects-mode",
    default=None,
    type=click.Choice(AFFECTS_FILES_MODES),
    help="Как применить --affects-file: replace (по умолчанию) / add / remove",
)
@click.option(
    "--clear-affects-files",
    is_flag=True,
    help="Очистить affects_files; в MCP то же — пустой список affects_files",
)
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None)
@click.pass_context
def task_update(
    ctx: click.Context,
    task_id: str,
    project: str,
    description: str | None,
    acceptance: str | None,
    priority: str | None,
    affects_files: tuple[str, ...],
    affects_mode: str | None,
    clear_affects_files: bool,
    author: str,
    reason: str | None,
) -> None:
    """Правит задачу: description, acceptance, priority, affects_files.

    ADO-067: раньше эти поля правились только из web-UI. Передавай только
    те опции, которые меняешь. Не меняет title и status (см. `task status`).

    AFT-021: `--affects-file` (повторяемый) с `--affects-mode replace|add|remove`
    правит набор затронутых файлов; `--clear-affects-files` очищает его.
    Пути вне корня проекта записываются с предупреждением (AFT-012).
    Отдельный флаг очистки нужен потому, что повторяемая опция не умеет
    передать пустой список — в MCP это `affects_files=[]`. Путь — метка
    локальности, а не файл: `../`, обратные слэши и абсолютные пути не
    нормализуются и не отвергаются; пустой путь и невидимые символы — ошибка.
    """
    from cod_doc.domain.entities import Priority
    from cod_doc.infra.db import transactional
    from cod_doc.services import task_service
    from cod_doc.services.task_service import TaskNotFoundError

    if clear_affects_files and (affects_files or affects_mode is not None):
        console.print(
            "[red]--clear-affects-files не сочетается с --affects-file / --affects-mode.[/red]"
        )
        sys.exit(1)
    if affects_mode is not None and not affects_files:
        console.print("[red]--affects-mode без --affects-file: нечего применять.[/red]")
        sys.exit(1)
    touch_files = clear_affects_files or bool(affects_files)

    if description is None and acceptance is None and priority is None and not touch_files:
        console.print(
            "[red]Нечего менять: передай хотя бы --description / --acceptance / --priority"
            " / --affects-file / --clear-affects-files.[/red]"
        )
        sys.exit(1)

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)
    changed: list[str] = []
    warnings: list[str] = []

    try:
        with transactional(sf) as session:
            pid = _require_project_id(session, project)
            if description is not None:
                task_service.update_description(
                    session,
                    project_id=pid,
                    task_id=task_id,
                    new_description=description,
                    author=author,
                    reason=reason,
                )
                changed.append("description")
            if acceptance is not None:
                task_service.update_acceptance(
                    session,
                    project_id=pid,
                    task_id=task_id,
                    new_acceptance=acceptance,
                    author=author,
                    reason=reason,
                )
                changed.append("acceptance")
            if priority is not None:
                task_service.update_priority(
                    session,
                    project_id=pid,
                    task_id=task_id,
                    new_priority=Priority(priority),
                    author=author,
                    reason=reason,
                )
                changed.append("priority")
            if touch_files:
                change = task_service.update_affects_files(
                    session,
                    project_id=pid,
                    task_id=task_id,
                    paths=list(affects_files),
                    mode=affects_mode or AffectsFilesMode.REPLACE,
                    author=author,
                    reason=reason,
                )
                warnings.extend(change.warnings)
                if change.changed:
                    changed.append("affects_files")
    except TaskNotFoundError:
        console.print(f"[red]Task '{task_id}' not found.[/red]")
        sys.exit(1)
    except ValueError as exc:
        console.print(f"[red]{escape(str(exc))}[/red]")
        sys.exit(1)

    for warning in warnings:
        console.print(f"[yellow]⚠ {escape(warning)}[/yellow]")
    if not changed:
        console.print(f"[green]✅ {escape(task_id)}: без изменений[/green]")
        return
    console.print(f"[green]✅ {escape(task_id)}: обновлено — {', '.join(changed)}[/green]")


# ──────────────────────────────────────────────────────────────────────────────
# task move
# ──────────────────────────────────────────────────────────────────────────────


@task.command("move")
@click.argument("task_ids", nargs=-1, required=True)
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--plan", "plan_scope", required=True, help="Scope плана (напр. adoption-2026-08)")
@click.option("--section", "section_letter", required=True, help="Буква целевой секции")
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None)
@click.option("--dry-run", is_flag=True, help="Показать, что будет перенесено, и откатить")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def task_move(
    ctx: click.Context,
    task_ids: tuple[str, ...],
    project: str,
    plan_scope: str,
    section_letter: str,
    author: str,
    reason: str | None,
    dry_run: bool,
    as_json: bool,
) -> None:
    """Переложить задачи в другую секцию того же плана (группировка бэклога).

    Секция задаётся буквой в пределах плана. Смена плана не поддерживается:
    задача и секция обязаны принадлежать одному плану.

    Одна транзакция на весь батч: ошибка на любой задаче откатывает перенос.
    Каждая задача получает свою ревизию и своё событие.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import plan_service, task_service
    from cod_doc.services.task_service import (
        CrossPlanMoveError,
        SectionNotFoundError,
        TaskNotFoundError,
    )

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    moved: list[str] = []
    skipped: list[str] = []

    try:
        with transactional(sf, commit=not dry_run) as session:
            project_id = _require_project_id(session, project)
            plan = plan_service.get_by_scope(session, plan_scope, project_id=project_id)
            if plan is None or plan.row_id is None:
                console.print(
                    f"Plan '{printable(plan_scope)}' not found in project '{printable(project)}'.",
                    style="red",
                    markup=False,
                )
                sys.exit(1)
            section = plan_service.get_section_by_letter(
                session, plan.row_id, section_letter, project_id=project_id
            )
            if section is None or section.row_id is None:
                console.print(
                    f"[red]Section '{section_letter}' not found in plan {plan_scope!r}.[/red]"
                )
                sys.exit(1)

            for task_id in task_ids:
                current = task_service.get(session, task_id, project_id=project_id)
                if current is None:
                    raise TaskNotFoundError(task_id)
                if current.section_id == section.row_id:
                    skipped.append(task_id)
                    continue
                task_service.move_to_section(
                    session,
                    project_id=project_id,
                    task_id=task_id,
                    new_section_id=section.row_id,
                    author=author,
                    reason=reason,
                )
                moved.append(task_id)
    except TaskNotFoundError as exc:
        console.print(f"[red]Task '{exc}' not found.[/red]")
        sys.exit(1)
    except (SectionNotFoundError, CrossPlanMoveError) as exc:
        console.print(f"[red]{exc}[/red]")
        sys.exit(1)

    if as_json:
        # ADO-176: машинный вывод — через click.echo, не rich.
        click.echo(
            _json.dumps(
                {
                    "moved": moved,
                    "skipped": skipped,
                    "section": section_letter.upper(),
                    "plan_scope": plan_scope,
                    "committed": not dry_run,
                    "dry_run": dry_run,
                },
                ensure_ascii=False,
            )
        )
        return

    prefix = "[yellow]dry-run:[/yellow] " if dry_run else "[green]✅[/green] "
    console.print(
        f"{prefix}перенесено {len(moved)} → секция {section_letter.upper()} "
        f"({plan_scope}); пропущено (уже там): {len(skipped)}"
    )


@task.command("move-plan")
@click.argument("task_ids", nargs=-1)
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--plan", "plan_scope", required=True, help="Scope целевого плана")
@click.option("--section", "section_letter", required=True, help="Буква целевой секции")
@click.option(
    "--from-section",
    default=None,
    help="Перенести всю секцию: '<scope>:<буква>' вместо списка TASK_IDS",
)
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None)
@click.option(
    "--continue-on-error",
    is_flag=True,
    help="Не откатывать батч на ошибке задачи — копить ошибки и переносить остальные",
)
@click.option("--dry-run", is_flag=True, help="Показать, что будет перенесено, и откатить")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def task_move_plan(
    ctx: click.Context,
    task_ids: tuple[str, ...],
    project: str,
    plan_scope: str,
    section_letter: str,
    from_section: str | None,
    author: str,
    reason: str | None,
    continue_on_error: bool,
    dry_run: bool,
    as_json: bool,
) -> None:
    """Перенести задачи в секцию ДРУГОГО плана того же проекта (ADO-243).

    Внутри одного плана — `task move`. Сохраняются task_id, статус, замок,
    ревизии, документы задачи, связи с историями и зависимости. Задачи —
    списком TASK_IDS или всей секцией через --from-section scope:буква.
    Задачу на чужом замке не переносит: сначала `task release`.

    Одна транзакция на батч; каждая задача получает ревизию и событие
    task.plan_changed. Рёбра зависимостей, оказавшиеся между планами,
    печатаются предупреждением: critical-path/forward/reverse их не видят.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import task_service
    from cod_doc.services.checkout_service import CheckoutConflictError
    from cod_doc.services.task_service import (
        CrossPlanMoveError,
        SectionNotFoundError,
        TaskNotFoundError,
    )

    if bool(task_ids) == bool(from_section):
        console.print("[red]Нужно ровно одно: TASK_IDS или --from-section.[/red]")
        sys.exit(1)

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    try:
        with transactional(sf, commit=not dry_run) as session:
            project_id = _require_project_id(session, project)
            res = task_service.move_tasks_to_plan(
                session,
                project_id=project_id,
                plan_scope=plan_scope,
                section_letter=section_letter,
                author=author,
                task_ids=list(task_ids) if task_ids else None,
                from_section=from_section,
                reason=reason,
                continue_on_error=continue_on_error,
            )
            moved = [t.task_id for t in res.moved]
    except TaskNotFoundError as exc:
        console.print(f"[red]Task '{exc}' not found.[/red]")
        sys.exit(1)
    except (SectionNotFoundError, CrossPlanMoveError, CheckoutConflictError, ValueError) as exc:
        console.print(f"[red]{exc}[/red]")
        sys.exit(1)

    if as_json:
        # ADO-176: машинный вывод — через click.echo, не rich.
        click.echo(
            _json.dumps(
                {
                    "moved": moved,
                    "skipped": res.skipped,
                    "errors": res.errors,
                    "warnings": res.warnings,
                    "section": res.section_letter,
                    "plan_scope": res.plan_scope,
                    "committed": not dry_run,
                    "dry_run": dry_run,
                },
                ensure_ascii=False,
            )
        )
        return

    prefix = "[yellow]dry-run:[/yellow] " if dry_run else "[green]✅[/green] "
    console.print(
        f"{prefix}перенесено {len(moved)} → {res.plan_scope}/{res.section_letter}; "
        f"пропущено (уже там): {len(res.skipped)}; ошибок: {len(res.errors)}"
    )
    for err in res.errors:
        console.print(f"  {err['task_id']}: {err['message']}", style="red", markup=False)
    for warning in res.warnings:
        console.print(f"  ⚠ {warning}", style="yellow", markup=False)


# ──────────────────────────────────────────────────────────────────────────────
# task complete
# ──────────────────────────────────────────────────────────────────────────────


@task.command("complete")
@click.argument("task_id")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--commit", default=None, help="Git commit SHA")
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None, help="Итог закрытия — виден на карточке задачи")
@click.option(
    "--pr",
    # IntRange: `--pr 0` — ошибка click с текстом, а не ValueError сервиса трейсбеком.
    type=click.IntRange(min=1),
    default=None,
    help="Номер PR/MR, которым закрыта задача",
)
@click.pass_context
def task_complete(
    ctx: click.Context,
    task_id: str,
    project: str,
    commit: str | None,
    author: str,
    reason: str | None,
    pr: int | None,
) -> None:
    """Complete a task (validates blocking deps are done first)."""
    from cod_doc.infra.db import transactional
    from cod_doc.services.task_service import (
        TaskAlreadyDoneError,
        TaskBlockedError,
        TaskNotFoundError,
        complete,
    )

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    try:
        with transactional(sf) as session:
            t = complete(
                session,
                project_id=_require_project_id(session, project),
                task_id=task_id,
                author=author,
                commit_sha=commit,
                reason=reason,
                pr=pr,
            )
    except TaskNotFoundError:
        console.print(f"[red]Task '{task_id}' not found.[/red]")
        sys.exit(1)
    except TaskAlreadyDoneError:
        console.print(f"[yellow]{task_id} is already done.[/yellow]")
        return
    except TaskBlockedError as exc:
        console.print(f"[red]Blocked: {exc}[/red]")
        sys.exit(1)

    console.print(f"[green]✅ {t.task_id} marked done.[/green]")
    if t.completed_commit:
        console.print(f"   Commit: {t.completed_commit}")


# ──────────────────────────────────────────────────────────────────────────────
# task remove-dep
# ──────────────────────────────────────────────────────────────────────────────


@task.command("remove-dep")
@click.argument("task_id")
@click.argument("blocker_id")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--author", default="cli", show_default=True)
@click.option("--reason", default=None)
@click.pass_context
def task_remove_dep(
    ctx: click.Context,
    task_id: str,
    blocker_id: str,
    project: str,
    author: str,
    reason: str | None,
) -> None:
    """Remove a dependency edge (TASK_ID is no longer blocked by BLOCKER_ID)."""
    from cod_doc.infra.db import transactional
    from cod_doc.services.task_service import (
        DependencyNotFoundError,
        TaskNotFoundError,
        remove_dependency,
    )

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    # Phase 1: validate project (read-only — sys.exit here is safe)
    with transactional(sf) as session:
        pid = _require_project_id(session, project)

    # Phase 2: write (separate transaction — no sys.exit inside this block)
    try:
        with transactional(sf) as session:
            t = remove_dependency(
                session,
                project_id=pid,
                task_id=task_id,
                blocker_task_id=blocker_id,
                author=author,
                reason=reason,
            )
    except TaskNotFoundError as exc:
        console.print(f"[red]Task '{exc}' not found.[/red]")
        sys.exit(1)
    except DependencyNotFoundError as exc:
        console.print(f"[red]{exc}[/red]")
        sys.exit(1)

    console.print(f"[green]✅ {t.task_id}: dependency on {blocker_id} removed.[/green]")


# ──────────────────────────────────────────────────────────────────────────────
# task add-dep
# ──────────────────────────────────────────────────────────────────────────────

#: Зелёная строка по op из `task_service.add_dependency` (None — ничего не записано).
_ADD_DEP_MESSAGES: dict[DependencyOp | None, str] = {
    "add_dependency": "ребро добавлено",
    "update_dependency_note": "note обновлён",
    "adopt_dependency": "записана ревизия-легализация, данные не менялись",
    None: "без изменений",
}


@task.command("add-dep")
@click.argument("task_id")
@click.argument("blocker_id")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--note", required=True, help="Мотивация связи — ложится в dependency.note")
@click.option("--author", default="cli", show_default=True, help="Автор ревизии")
@click.option("--reason", default=None, help="Причина правки для ревизии")
@click.option(
    "--adopt",
    is_flag=True,
    help="Легализовать уже стоящее ребро: ревизия без изменения данных",
)
@click.option(
    "--kind",
    default="blocks",
    show_default=True,
    help="Тип ребра dependency.kind; цикл проверяется только по рёбрам того же kind",
)
@click.option("--json", "as_json", is_flag=True, help="Вывод в JSON")
@click.pass_context
def task_add_dep(
    ctx: click.Context,
    task_id: str,
    blocker_id: str,
    project: str,
    note: str,
    author: str,
    reason: str | None,
    adopt: bool,
    kind: str,
    as_json: bool,
) -> None:
    """Поставить ребро: TASK_ID блокируется BLOCKER_ID, с обязательным note.

    Upsert (RFC 26 §3.2, ADO-202): ребра нет — создаётся; есть с другим note —
    note обновляется; есть с тем же — ничего не пишется; --adopt при совпадении
    пишет ревизию без изменения данных. Ребро, замыкающее цикл, и петля
    отвергаются с путём цикла. Обратная операция — `task remove-dep`.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import task_service
    from cod_doc.services.task_service import TaskNotFoundError

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    # Phase 1: validate project (read-only — sys.exit here is safe)
    with transactional(sf) as session:
        pid = _require_project_id(session, project)

    # Phase 2: write (separate transaction — no sys.exit inside this block)
    try:
        with transactional(sf) as session:
            change = task_service.add_dependency(
                session,
                project_id=pid,
                task_id=task_id,
                blocker_task_id=blocker_id,
                note=note,
                author=author,
                reason=reason,
                adopt=adopt,
                kind=kind,
            )
            warnings = task_service.dependency_warnings(
                session,
                project_id=pid,
                task_id=task_id,
                blocker_task_id=blocker_id,
                kind=kind,
            )
    except TaskNotFoundError as exc:
        console.print(f"[red]Task '{exc}' not found.[/red]")
        sys.exit(1)
    except ValueError as exc:
        # DependencyCycleError — подкласс ValueError; текст несёт путь цикла.
        console.print(str(exc), style="red", markup=False)
        sys.exit(1)

    if as_json:
        click.echo(
            _json.dumps(
                {
                    "task_id": task_id,
                    "blocker_id": blocker_id,
                    "op": change.op,
                    "kind": kind,
                    "warnings": warnings,
                },
                ensure_ascii=False,
            )
        )
        return

    console.print(f"[green]✅ {task_id} ← {blocker_id}: {_ADD_DEP_MESSAGES[change.op]}.[/green]")
    for w in warnings:
        console.print(f"⚠ {w['code']}: {w['message']}", style="yellow", markup=False)


# ──────────────────────────────────────────────────────────────────────────────
# task checkout / release
# ──────────────────────────────────────────────────────────────────────────────


@task.command("checkout")
@click.argument("task_id")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--agent", default="cli", show_default=True, help="Lock holder")
@click.option(
    "--expect",
    "expected_statuses",
    multiple=True,
    help="Allowed pre-checkout statuses (repeatable; default: todo, pending)",
)
@click.option(
    "--offline",
    is_flag=True,
    help="Remote unreachable: take a provisional lock; the next push/pull leases it (CLO-031)",
)
@click.pass_context
def task_checkout(
    ctx: click.Context,
    task_id: str,
    project: str,
    agent: str,
    expected_statuses: tuple[str, ...],
    offline: bool,
) -> None:
    """Atomically lock TASK_ID and move it to in-progress.

    ADO-039 makes this the only legal path out of `pending`: `task status`
    refuses the direct transition. Until ADO-157 the command existed only as
    the MCP tool, so a CLI-only workflow could not follow the protocol at all.

    With a remote configured (CLO-031) the lock is leased on the remote first:
    SYNC-108 — taken by another agent/replica, SYNC-109 — remote unreachable
    (use --offline), SYNC-110 — remote misconfigured.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import checkout_service
    from cod_doc.services.checkout_service import CheckoutConflictError, CheckoutStatusError
    from cod_doc.services.sync_service.errors import SyncError

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    # Событие `task.checked_out` пишет сам сервис — второй emit у вызывающего
    # давал два события на одно действие (см. checkout_service.py).
    try:
        with transactional(sf) as session:
            result = checkout_service.checkout(
                session,
                task_id,
                project_id=_require_project_id(session, project),
                agent=agent,
                expected_statuses=list(expected_statuses) or None,
                offline=offline,
            )
    except LookupError:
        console.print(f"[red]Task '{task_id}' not found.[/red]")
        sys.exit(1)
    except CheckoutConflictError as exc:
        # 409: чужой замок (SYNC-108 — на remote). Повторять бесполезно — это
        # не гонка, а занятость.
        console.print(f"[red]{exc}[/red]")
        sys.exit(1)
    except (CheckoutStatusError, SyncError) as exc:
        console.print(f"[red]{exc}[/red]")
        sys.exit(1)

    lease = {"leased": ", аренда на remote", "offline": ", провизорный замок (офлайн)"}.get(
        result.lease or "", ""
    )
    if result.idempotent:
        console.print(
            f"[yellow]{task_id}: уже за {agent}, статус {result.new_status}{lease}[/yellow]"
        )
    else:
        console.print(
            f"[green]🔒 {task_id}: {result.expected_status_at_checkout} → "
            f"{result.new_status}, держит {agent}{lease}[/green]"
        )


@task.command("release")
@click.argument("task_id")
@click.option("--project", "-p", required=True, help="Project slug")
@click.option("--agent", default="cli", show_default=True, help="Lock holder")
@click.option("--force", is_flag=True, help="Release regardless of who holds the lock")
@click.pass_context
def task_release(
    ctx: click.Context,
    task_id: str,
    project: str,
    agent: str,
    force: bool,
) -> None:
    """Release the checkout lock on TASK_ID. Status is left unchanged."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import checkout_service
    from cod_doc.services.checkout_service import CheckoutConflictError

    cfg: Config = ctx.obj["config"]
    sf = _make_session(project, cfg)

    # `task.released` тоже пишет сервис.
    try:
        with transactional(sf) as session:
            result = checkout_service.release(
                session,
                task_id,
                project_id=_require_project_id(session, project),
                agent=agent,
                force=force,
            )
    except LookupError:
        console.print(f"[red]Task '{task_id}' not found.[/red]")
        sys.exit(1)
    except CheckoutConflictError as exc:
        console.print(f"[red]{exc} (сними с --force, если замок нужно сбросить)[/red]")
        sys.exit(1)

    if result.idempotent:
        console.print(f"[yellow]{task_id}: замка не было[/yellow]")
    else:
        console.print(f"[green]🔓 {task_id}: замок снят, статус {result.new_status}[/green]")
