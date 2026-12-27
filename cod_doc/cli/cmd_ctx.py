"""RFC 22 §3.3/3.4 (SYM-008 / ADO-057): `cod-doc ctx docs|get|drift|search|next`.

Read-only подкоманды, которые отдают контекст проекта для внешних
потребителей (ZAIrgRush, Orakul) поверх тех же сервисов, что и MCP-алиасы
`ctx_docs` / `context_get` / `ctx_drift` / `curator_next`. Все работают в
``commit=False``-транзакции, т.е. гарантированно ничего не пишут в БД.

`next` (RFC 25 §3.5, CUR-016) — зеркало MCP-тула `curator_next`: doc card
куратора, где четыре источника санитарии сведены в одну очередь действий.
"""

from __future__ import annotations

import fnmatch
import json as _json
from pathlib import Path
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast

import click
from rich.console import Console
from rich.table import Table

from cod_doc.cli._common import require_project_id_click as _require_project_id
from cod_doc.domain.entities import ContextDepth, ContextTargetKind
from cod_doc.logging_config import get_logger

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.config import Config
    from cod_doc.domain.entities import Document
    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.context_types import ContextPayload
    from cod_doc.services.drift_gate_service import GatePayload, GateReport
    from cod_doc.services.projection_service import DriftIssuePayload

console = Console()
log = get_logger("cli.ctx")


def _project_session(cfg: Config, project: str) -> tuple[sessionmaker[Session], Engine, Path]:
    """Open (session_factory, engine, root_path) for a registered project.

    Raises ``click.ClickException`` if the project is unknown.
    """
    from cod_doc.infra.db import db_for_entry

    entry = cfg.get_project(project)
    if not entry:
        raise click.ClickException(f"Проект не найден: {project}")
    factory, engine = db_for_entry(entry)
    root = Path(entry.path).expanduser().resolve()
    return factory, engine, root


def _resolve_extra_projects(
    session: Session, cfg: Config, project: str, slugs: list[str]
) -> dict[str, ProjectId]:
    """CUR-013: слаги из ``--projects`` → ``{slug: project_id}``.

    Резолв идёт сервисным слоем (``search_service``), а не через MCP: у CLI и
    у тула обязана быть одна и та же проверка «все проекты в одной БД».
    ``ValueError`` сервиса переводится в ``ClickException`` — пользователь
    видит сообщение, а не traceback.
    """
    from cod_doc.services import search_service

    if not slugs:
        return {}
    try:
        return search_service.resolve_cross_project_ids(
            session, project=project, projects=slugs, config=cfg
        )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc


def _normalise_path_patterns(raw: tuple[str, ...]) -> list[str]:
    """Развернуть повторяемые --paths и внутренние запятые в единый список."""
    out: list[str] = []
    for item in raw:
        for part in item.split(","):
            part = part.strip()
            if part:
                out.append(part)
    return out


def _doc_matches_paths(doc: Document, patterns: list[str]) -> bool:
    """True if doc.path or doc.doc_key matches any glob pattern."""
    if not patterns:
        return True
    for pat in patterns:
        if fnmatch.fnmatchcase(doc.path, pat) or fnmatch.fnmatchcase(doc.doc_key, pat):
            return True
    return False


class CompactDoc(TypedDict):
    doc_key: str
    path: str
    title: str
    type: str
    status: str
    projection_hash: str | None
    last_updated: str | None
    body: NotRequired[str]


class LinkAtRisk(TypedDict):
    raw: str
    kind: str
    broken_reason: str | None
    source_doc_key: str
    source_section_anchor: str


class CommentOutcome(TypedDict):
    """Судьба PR-комментария: при dry-run — ``body``, иначе адрес комментария."""

    action: str
    body: NotRequired[str]
    comment_id: NotRequired[int | None]
    url: NotRequired[str | None]


class CtxDriftPayload(TypedDict):
    project: str
    total_docs: int
    problem_count: int
    counts: dict[str, int]
    issues: list[DriftIssuePayload]
    changed_files: NotRequired[list[str]]
    gate: NotRequired[GatePayload]
    comment: NotRequired[CommentOutcome]


def _doc_to_compact(doc: Document) -> CompactDoc:
    """Минимальный стабильный словарь документа (компактнее ``doc_to_dict``)."""
    return {
        "doc_key": doc.doc_key,
        "path": doc.path,
        "title": doc.title,
        "type": str(doc.type),
        "status": str(doc.status),
        "projection_hash": doc.projection_hash,
        "last_updated": doc.last_updated.isoformat() if doc.last_updated else None,
    }


def _estimate_tokens(body: str | None) -> int:
    """Наивная эвристика: ~4 байта UTF-8 на токен для английского/кода.

    Не претендует на точность LLM-токенайзера; даёт стабильную верхнюю оценку
    для бюджетирования контекстного окна.
    """
    if not body:
        return 0
    return len(body.encode("utf-8")) // 4


def _collect_links_at_risk(
    session: Session, project_id: ProjectId, docs: list[Document]
) -> list[LinkAtRisk]:
    """Сломанные ссылки из переданных документов.

    Работает внутри ``commit=False``-сессии: ``resolve_section`` обновляет
    derived-таблицу ``link`` только в памяти, итоговый ``rollback`` сбрасывает
    любые изменения. Это позволяет честно считать ссылки ``broken`` без записи.
    """
    from cod_doc.services import doc_service, link_service

    at_risk: list[LinkAtRisk] = []
    for doc in docs:
        if doc.row_id is None:
            continue
        sections = doc_service.get_sections(session, doc.row_id, project_id=project_id)
        for section in sections:
            if section.row_id is None:
                continue
            # resolve_section синхронизирует и разрешает ссылки секции.
            link_service.resolve_section(session, section.row_id)
            at_risk.extend(
                {
                    "raw": link.raw,
                    "kind": link.kind.value,
                    "broken_reason": link.broken_reason,
                    "source_doc_key": doc.doc_key,
                    "source_section_anchor": section.anchor,
                }
                for link in link_service.list_for_section(session, section.row_id)
                if not link.resolved
            )
    return at_risk


@click.group()
def ctx() -> None:
    """Контекст проекта для внешних потребителей (docs / get / drift / search / next)."""


@ctx.command("docs")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option(
    "--paths",
    multiple=True,
    help="Glob-паттерн для фильтрации по path или doc_key; повторяемый",
)
@click.option(
    "--budget-tokens",
    type=int,
    default=None,
    help="Ограничить выборку документами, укладывающимися в бюджет токенов",
)
@click.option(
    "--include-body",
    is_flag=True,
    default=False,
    help="Включить отрендеренное тело документа в JSON (для prompt-контекста)",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def ctx_docs(
    ctx: click.Context,
    project: str,
    paths: tuple[str, ...],
    budget_tokens: int | None,
    include_body: bool,
    as_json: bool,
) -> None:
    """Список документов проекта с оценкой токенов и рискованными ссылками."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import doc_service

    cfg: Config = ctx.obj["config"]
    factory, engine, _root = _project_session(cfg, project)
    patterns = _normalise_path_patterns(paths)

    try:
        # commit=False гарантирует, что resolve_section не оставит изменений.
        with transactional(factory, commit=False) as session:
            project_id = _require_project_id(session, project)
            all_docs = doc_service.list_for_project(session, project_id)
            filtered = [d for d in all_docs if _doc_matches_paths(d, patterns)]

            # Применяем бюджет: идём в порядке doc_key, пока сумма токенов
            # не превысит заданный лимит.
            selected: list[Document] = []
            bodies: dict[str, str] = {}
            token_estimate = 0
            for doc in sorted(filtered, key=lambda d: d.doc_key):
                body = (
                    doc_service.render_body(session, doc.row_id, project_id=project_id)
                    if doc.row_id is not None
                    else None
                )
                doc_tokens = _estimate_tokens(body)
                if budget_tokens is not None and token_estimate + doc_tokens > budget_tokens:
                    continue
                selected.append(doc)
                token_estimate += doc_tokens
                if include_body and body:
                    bodies[doc.doc_key] = body

            links_at_risk = _collect_links_at_risk(session, project_id, selected)
            docs_out = [_doc_to_compact(d) for d in selected]
            for d in docs_out:
                if d["doc_key"] in bodies:
                    d["body"] = bodies[d["doc_key"]]
            payload = {
                "docs": docs_out,
                "links_at_risk": links_at_risk,
                "token_estimate": token_estimate,
            }
    finally:
        engine.dispose()

    if as_json:
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
        return

    console.rule(f"[bold]Контекст: документы — {project}[/bold]")
    console.print(f"Документов: [cyan]{len(docs_out)}[/cyan]")
    console.print(f"Оценка токенов: [cyan]{token_estimate}[/cyan]")
    console.print(f"Ссылок под риском: [cyan]{len(links_at_risk)}[/cyan]")
    if docs_out:
        table = Table(show_header=True, box=None, padding=(0, 1))
        table.add_column("Doc key", style="cyan", no_wrap=True)
        table.add_column("Тип")
        table.add_column("Статус")
        table.add_column("Заголовок")
        for d in docs_out:
            table.add_row(d["doc_key"], d["type"], d["status"], d["title"])
        console.print(table)
    if links_at_risk:
        console.print("[yellow]Ссылки под риском:[/yellow]")
        for link in links_at_risk:
            console.print(
                f"  • [{link['source_doc_key']}#{link['source_section_anchor']}] "
                f"{link['raw']} — {link['broken_reason']}"
            )


#: Значение длиннее в текстовом выводе `ctx get` обрезается; целиком — в ``--json``.
_CTX_GET_VALUE_CHARS = 200


def _echo_context(payload: ContextPayload) -> None:
    """Пакет текстом. Печатает ``click.echo``: rich съел бы ``[…]`` в заголовках."""
    for key, value in {**payload["target_summary"], **payload["core"]}.items():
        text = value if isinstance(value, str) else _json.dumps(value, ensure_ascii=False)
        if value not in (None, "", []):
            click.echo(f"{key}: {text[:_CTX_GET_VALUE_CHARS]}")
    meta = payload["meta"]
    totals = {str(slot): total for slot, total in meta["related_total"].items()}
    related: dict[str, list[dict[str, object]]] = _json.loads(_json.dumps(payload["related"]))
    for slot, entries in related.items():
        if not entries:
            continue
        total = totals.get(slot, len(entries))
        shown = f"{len(entries)} из {total}" if total > len(entries) else str(total)
        click.echo(f"\n{slot} ({shown}):")
        for e in entries:
            ids = ("ref", "sha", "adr_id", "doc_key", "story_id", "task_id", "key")
            ref = next((e[k] for k in ids if e.get(k)), "—")
            click.echo(f"  {ref} {e.get('title') or ''} — {e.get('why') or ''}")
            if blockers := cast("list[dict[str, str]]", e.get("blocked_by") or []):
                waits = ", ".join(f"{b['task_id']} ({b['status']})" for b in blockers)
                click.echo(f"    ждёт: {waits}")
            for key in ("note", "excerpt", "resolution", "description", "acceptance"):
                if body := e.get(key):
                    click.echo(f"    {key}: {str(body)[:_CTX_GET_VALUE_CHARS]}")
            if e.get("texts_truncated"):
                click.echo("    тексты урезаны бюджетом, полные — cod-doc task show")
    click.echo(
        f"\nуровень {meta['effective_depth']} (запрошен {meta['depth']}), "
        f"токенов {meta['tokens_used']}" + (", урезан бюджетом" if meta["truncated"] else "")
    )


@ctx.command("get")
@click.argument("target_kind", type=click.Choice([k.value for k in ContextTargetKind]))
@click.argument("target_id")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option(
    "--depth",
    type=click.Choice([d.value for d in ContextDepth]),
    default=ContextDepth.L1.value,
    show_default=True,
    help="L0 — метаданные, L1 — тело и прямые связи, L2 — цепочки и след реализации",
)
@click.option(
    "--token-budget", type=int, default=8000, show_default=True, help="Потолок пакета в токенах"
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def ctx_get(
    ctx: click.Context,
    target_kind: str,
    target_id: str,
    project: str,
    depth: str,
    token_budget: int,
    as_json: bool,
) -> None:
    """Пакет контекста цели (зеркало MCP ``context_get``): `ctx get story US-001 --depth L2`."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import context_service

    cfg: Config = ctx.obj["config"]
    factory, engine, _root = _project_session(cfg, project)
    entry = cfg.get_project(project)
    try:
        with transactional(factory, commit=False) as session:
            payload = context_service.context_get(
                session,
                _require_project_id(session, project),
                target_kind,
                target_id,
                depth=depth,
                token_budget=token_budget,
                master_content=context_service.read_master(entry.master_path) if entry else None,
            )
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        engine.dispose()

    if as_json:
        click.echo(_json.dumps(payload, ensure_ascii=False, indent=2))
        return
    _echo_context(payload)


@ctx.command("drift")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option(
    "--changed-files",
    multiple=True,
    help="Сузить выборку до этих repo-относительных путей; повторяемый, допускает запятые",
)
@click.option(
    "--pr",
    type=int,
    default=None,
    help="Номер PR: без --changed-files берёт список файлов из него (`gh pr view`)",
)
@click.option(
    "--repo",
    default=None,
    help="OWNER/NAME для `gh` (по умолчанию — репозиторий по пути проекта)",
)
@click.option(
    "--comment",
    "post_comment",
    is_flag=True,
    default=False,
    help="Оставить/обновить комментарий гейта в --pr (идемпотентно, по маркеру)",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="С --comment: показать тело комментария, ничего не отправляя",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def ctx_drift(
    ctx: click.Context,
    project: str,
    changed_files: tuple[str, ...],
    pr: int | None,
    repo: str | None,
    post_comment: bool,
    dry_run: bool,
    as_json: bool,
) -> None:
    """DB↔markdown дрейф проекта (тот же shape, что и MCP ``ctx_drift``).

    С ``--changed-files`` / ``--pr`` превращается в drift-гейт PR (SYM-010):
    выборка сужается до затронутых файлов, к дрейфу добавляются нерезолвящиеся
    ссылки и frontmatter, а ``--comment`` кладёт находки в PR одним
    комментарием под маркером ``cod-doc:drift-gate:<project>``. Повторный
    прогон обновляет тот же комментарий.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import drift_gate_service, gh_service, projection_service

    cfg: Config = ctx.obj["config"]
    factory, engine, root = _project_session(cfg, project)

    if post_comment and pr is None:
        raise click.ClickException("--comment требует --pr N")

    files: list[str] | None = _normalise_path_patterns(changed_files) or None
    if files is None and pr is not None:
        try:
            files = gh_service.pr_changed_files(pr, repo=repo, cwd=root)
        except gh_service.GhError as exc:
            raise click.ClickException(str(exc)) from exc

    try:
        with transactional(factory, commit=False) as session:
            project_id = _require_project_id(session, project)
            report = projection_service.detect_project_drift(
                session, project_id, root_path=root, paths=files
            )
            gate = (
                drift_gate_service.collect(
                    session,
                    project=project,
                    project_id=project_id,
                    root_path=root,
                    changed_files=files,
                )
                if files is not None
                else None
            )
    finally:
        engine.dispose()

    comment_info: CommentOutcome | None = None
    if gate is not None and post_comment and pr is not None:
        body = drift_gate_service.render_comment(gate, pr=pr)
        if dry_run:
            comment_info = {"action": "dry_run", "body": body}
        else:
            try:
                ref = gh_service.upsert_marker_comment(
                    pr,
                    body,
                    drift_gate_service.marker(project),
                    repo=repo,
                    cwd=root,
                )
            except gh_service.GhError as exc:
                raise click.ClickException(str(exc)) from exc
            comment_info = {
                "action": ref.action,
                "comment_id": ref.comment_id,
                "url": ref.url,
            }

    payload: CtxDriftPayload = {
        "project": project,
        "total_docs": report.total_docs,
        "problem_count": report.problem_count,
        "counts": report.counts,
        "issues": [item.as_payload() for item in report.issues],
    }
    if files is not None:
        payload["changed_files"] = files
    if gate is not None:
        payload["gate"] = gate.as_dict()
    if comment_info is not None:
        payload["comment"] = comment_info

    if as_json:
        print(_json.dumps(payload, ensure_ascii=False, indent=2))
        return

    console.rule(f"[bold]Контекст: дрейф — {project}[/bold]")
    if files is not None:
        console.print(f"Файлов из PR/фильтра: [cyan]{len(files)}[/cyan]")
    console.print("  " + "  ".join(f"{status}: {count}" for status, count in report.counts.items()))
    console.print(f"Всего документов: {report.total_docs}")
    console.print(f"Проблем: [cyan]{report.problem_count}[/cyan]")

    if report.issues:
        table = Table(show_header=True, box=None, padding=(0, 1))
        table.add_column("Статус", width=18)
        table.add_column("Doc key", style="cyan")
        table.add_column("Путь", style="dim")
        for item in report.issues:
            table.add_row(
                item.report.status.value,
                item.doc_key,
                item.path,
            )
        console.print(table)
    else:
        console.print("[green]✅ Дрейф не обнаружен.[/green]")

    if gate is not None:
        _render_gate(gate, comment_info)


def _render_gate(gate: GateReport, comment_info: CommentOutcome | None) -> None:
    """Человекочитаемая часть drift-гейта: находки + судьба комментария."""
    console.print(f"Находок гейта: [cyan]{gate.finding_count}[/cyan] ({gate.counts_by_rule})")
    if gate.findings:
        gate_table = Table(show_header=True, box=None, padding=(0, 1))
        gate_table.add_column("Правило", width=12)
        gate_table.add_column("Код", width=22)
        gate_table.add_column("Sev", width=8)
        gate_table.add_column("Файл", style="dim")
        gate_table.add_column("Находка")
        for finding in gate.findings:
            gate_table.add_row(
                finding.rule, finding.code, finding.severity, finding.path, finding.title
            )
        console.print(gate_table)
    if comment_info is None:
        return
    if comment_info["action"] == "dry_run":
        console.print("[yellow]dry-run — комментарий не отправлен:[/yellow]")
        console.print(comment_info["body"])
        return
    console.print(
        f"Комментарий [{comment_info['action']}]: "
        f"id={comment_info['comment_id']} {comment_info['url']}"
    )


_CTX_SEARCH_DEFAULT_LIMIT = 20


@ctx.command("search")
@click.argument("query")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option(
    "--scope",
    type=click.Choice(["task", "doc", "story", "adr", "finding", "question", "assist"]),
    default=None,
    help="Ограничить поиск одним kind'ом",
)
@click.option(
    "--limit",
    default=_CTX_SEARCH_DEFAULT_LIMIT,
    type=int,
    show_default=True,
    help="Лимит хитов на kind",
)
@click.option(
    "--projects",
    default=None,
    help="Ещё слаги через запятую: искать по ним вместе с --project (общая hub-БД)",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def ctx_search(
    ctx: click.Context,
    query: str,
    project: str,
    scope: str | None,
    limit: int,
    projects: str | None,
    as_json: bool,
) -> None:
    """Поиск по проекту (FTS5) — тот же движок, что и ``cod-doc search``.

    ``--projects a,b`` (CUR-013) расширяет запрос на соседние проекты той же
    БД: один FTS5-индекс, одна шкала bm25, ``--limit`` на kind применяется к
    объединённой выдаче. Проект с другим ``db_url`` — ошибка, а не молчаливо
    урезанный результат.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import search_service

    cfg: Config = ctx.obj["config"]
    factory, engine, _root = _project_session(cfg, project)
    slugs = search_service.split_project_slugs(projects)

    try:
        with transactional(factory, commit=False) as session:
            project_id = _require_project_id(session, project)
            extra = _resolve_extra_projects(session, cfg, project, slugs)
            result = search_service.search(
                session,
                project_id=project_id,
                query=query,
                scope=scope,
                limit=limit,
                project_ids=list(extra.values()),
            )
    except search_service.SearchIndexMissing as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        engine.dispose()

    if as_json:
        click.echo(_json.dumps(result, ensure_ascii=False, indent=2))
        return

    scope_label = ", ".join([project, *extra])
    console.rule(f"[bold]Контекст: поиск — {scope_label}[/bold]")
    if result["total"] == 0:
        console.print(f"[dim]Ничего не найдено по запросу {query!r}.[/dim]")
        return

    console.print(f"Найдено: [cyan]{result['total']}[/cyan]")
    for kind, hits in result["by_kind"].items():
        if not hits:
            continue
        table = Table(title=f"{kind.upper()} ({len(hits)})", show_header=True)
        table.add_column("Ref", style="cyan", no_wrap=True)
        if extra:
            table.add_column("Проект", style="magenta", no_wrap=True)
        table.add_column("Title")
        table.add_column("Snippet")
        for h in hits:
            snippet = h["snippet"].replace("<mark>", "[bold yellow]").replace("</mark>", "[/]")
            row = [h["ref"], h["title"], snippet]
            if extra:
                row.insert(1, h.get("project") or "—")
            table.add_row(*row)
        console.print(table)


#: Столько пунктов очереди показывает `ctx next` без `--limit`.
_CTX_NEXT_DEFAULT_LIMIT = 10


@ctx.command("next")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option(
    "--limit",
    default=_CTX_NEXT_DEFAULT_LIMIT,
    type=int,
    show_default=True,
    help="Сколько пунктов очереди показать",
)
@click.option(
    "--include-skill-bodies",
    is_flag=True,
    default=False,
    help="Добавить тела скиллов в navigation.applicable_skills (по умолчанию — имя и описание)",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def ctx_next(
    ctx: click.Context,
    project: str,
    limit: int,
    include_skill_bodies: bool,
    as_json: bool,
) -> None:
    """Doc card куратора: что протухло и за что браться первым (CUR-016).

    Тот же shape, что и MCP ``curator_next``: дрейф проекции, нерезолвящиеся
    ссылки, протухшие записи реестра хэшей ``MASTER.md`` и открытые findings
    — одной очередью с готовой командой на каждый пункт. Read-only.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import curator_service

    cfg: Config = ctx.obj["config"]
    factory, engine, root = _project_session(cfg, project)

    try:
        # commit=False: сборщик ссылок синхронизирует derived-таблицу `link`
        # в памяти, и финальный rollback обязан её сбросить.
        with transactional(factory, commit=False) as session:
            project_id = _require_project_id(session, project)
            payload = curator_service.next(
                session,
                project_id=project_id,
                root_path=root,
                master_path=root / "MASTER.md",
                limit=limit,
                project_slug=project,
                include_skill_bodies=include_skill_bodies,
            )
    finally:
        engine.dispose()

    payload["card"]["drift"]["project"] = project
    if as_json:
        out = {"project": project, **payload}
        click.echo(_json.dumps(out, ensure_ascii=False, indent=2))
        return

    counts = payload["meta"]["counts"]
    priority = payload["priority"]

    console.rule(f"[bold]Контекст: очередь куратора — {project}[/bold]")
    console.print(
        "  "
        + "  ".join(
            f"{name}: {counts[name]}"
            for name in ("drift_issues", "drift_advisory", "links", "master", "findings")
        )
    )
    console.print(f"Пунктов очереди: [cyan]{counts['priority_total']}[/cyan]")

    if not priority:
        console.print("[green]✅ Очередь пуста — корпус в синхроне.[/green]")
        return

    table = Table(show_header=True, box=None, padding=(0, 1))
    table.add_column("#", width=3, justify="right")
    table.add_column("Вид", width=8)
    table.add_column("Ref", style="cyan", no_wrap=True)
    table.add_column("Почему", style="dim")
    table.add_column("Команда")
    for i, item in enumerate(priority, start=1):
        table.add_row(
            str(i),
            item["kind"],
            item["ref"],
            item["reason"],
            item["suggested_action"],
        )
    console.print(table)

    if payload["meta"]["truncated"]:
        console.print(
            f"[yellow]Показаны первые {len(priority)} из {counts['priority_total']} — "
            f"увеличь --limit.[/yellow]"
        )


@ctx.command("sweep")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option(
    "--apply",
    is_flag=True,
    default=False,
    help="Писать в БД (по умолчанию — сухой прогон: тот же план, без записи)",
)
@click.option(
    "--sync",
    "with_sync",
    is_flag=True,
    default=False,
    help="Выгрузить файлы в клон куратора и обновить PR curator/sync (только с --apply)",
)
@click.option(
    "--propose",
    is_flag=True,
    default=False,
    help="LLM-предлагатели: новые цели битых ссылок как doc_patch (только с --apply)",
)
@click.option("--max-auto", default=None, type=int, help="Потолок записей за прогон")
@click.option("--author", default="agent:curator", show_default=True)
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def ctx_sweep(
    ctx: click.Context,
    project: str,
    apply: bool,
    with_sync: bool,
    propose: bool,
    max_auto: int | None,
    author: str,
    as_json: bool,
) -> None:
    """Прогон куратора (RFC 28, ACU-004): сам в БД, файлы в клон, прочее — отчёт.

    Зеркало MCP ``curator_sweep``. Без ``--apply`` ничего не пишет — ни в БД,
    ни в клон. Файлы чекаута владельца прогон не трогает никогда.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import curator_sweep_service

    if with_sync and not apply:
        raise click.UsageError("--sync пишет наружу (ветка и PR) и требует --apply")
    if propose and not apply:
        raise click.UsageError("--propose создаёт предложения (approval) и требует --apply")
    cfg: Config = ctx.obj["config"]
    entry = cfg.get_project(project)
    if entry is None:
        raise click.ClickException(f"Проект не найден: {project}")
    factory, engine, _root = _project_session(cfg, project)
    try:
        with transactional(factory, commit=apply) as session:
            report = curator_sweep_service.sweep_project(
                session,
                _require_project_id(session, project),
                entry=entry,
                apply=apply,
                sync=with_sync,
                propose=propose,
                max_auto=max_auto
                if max_auto is not None
                else curator_sweep_service.DEFAULT_MAX_AUTO,
                author=author,
            )
    finally:
        engine.dispose()

    payload = {"project": project, **report.to_dict()}
    if as_json:
        click.echo(_json.dumps(payload, ensure_ascii=False, indent=2))
        return

    mode = "запись" if apply else "сухой прогон"
    console.rule(f"[bold]Прогон куратора — {project} ({mode})[/bold]")
    actions = report.repair["actions"] if report.repair else []
    planned = [a for a in actions if not a["skipped"]]
    console.print(f"В БД: починка {len(planned)}, раскладка {len(report.placed)}")
    if report.sync is not None:
        console.print(
            f"Клон: выгружено {len(report.sync['exported'])}, "
            f"удалено {len(report.sync['deleted'])}, PR: {report.sync['pr_url'] or '—'}"
        )
    for note in report.capped:
        console.print(f"[yellow]Потолок: {note}[/yellow]")
    console.print(f"Человеку: [cyan]{len(report.reported)}[/cyan]")
    for item in report.reported:
        console.print(f"  {item['kind']:<18} {item['ref']}  [dim]{item['reason']}[/dim]")


@ctx.command("sync")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--author", default="agent:curator", show_default=True)
@click.option("--json", "as_json", is_flag=True, default=False, help="Вывод в JSON")
@click.pass_context
def ctx_sync(ctx: click.Context, project: str, author: str, as_json: bool) -> None:
    """Выгрузить проекции в клон куратора и обновить draft PR ``curator/sync``.

    Зеркало MCP ``curator_sync`` (RFC 28 §3.8, ACU-003). Пишет только в клон
    ``<COD_DOC_HOME>/curator/<slug>`` и в ветку ``curator/sync`` на remote;
    чекаут владельца и ``main`` не трогаются.
    """
    from cod_doc.infra.db import transactional
    from cod_doc.services import curator_sync_service

    cfg: Config = ctx.obj["config"]
    entry = cfg.get_project(project)
    if entry is None:
        raise click.ClickException(f"Проект не найден: {project}")
    factory, engine, _root = _project_session(cfg, project)
    try:
        with transactional(factory) as session:
            report = curator_sync_service.sync_project(
                session, _require_project_id(session, project), entry=entry, author=author
            )
    except curator_sync_service.GitError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        engine.dispose()

    payload = {"project": project, **report.to_dict()}
    if as_json:
        click.echo(_json.dumps(payload, ensure_ascii=False, indent=2))
        return
    state = "пересобрана" if report.rebuilt else "продолжена"
    console.print(f"Ветка {report.branch} {state} от {report.base}")
    console.print(
        f"Выгружено {len(report.exported)}, удалено {len(report.deleted)}, "
        f"пропущено {len(report.skipped)}"
    )
    for item in report.skipped:
        console.print(f"  [yellow]{item['path']}[/yellow]  [dim]{item['reason']}[/dim]")
    console.print(f"PR: {report.pr_url or '—'}")


@ctx.command("structure")
@click.option("--project", "-p", required=True)
@click.option("--head-sha", default=None)
@click.option("--fingerprint", "snapshot_fingerprint", default=None)
@click.option("--scope", "scope_refs", multiple=True)
@click.option("--budget-tokens", default=4000, type=int)
@click.option("--depth", "dependency_depth", default=1, type=int)
@click.pass_context
def ctx_structure(
    ctx: click.Context,
    project: str,
    head_sha: str | None,
    snapshot_fingerprint: str | None,
    scope_refs: tuple[str, ...],
    budget_tokens: int,
    dependency_depth: int,
) -> None:
    """Pinned BFS structure slice. Requires head SHA or snapshot fingerprint."""
    from cod_doc.infra.db import transactional
    from cod_doc.services.structure_context import build_structure_context
    from cod_doc.services.structure_protocol import StructureProtocolError

    cfg: Config = ctx.obj["config"]
    factory, engine, _root = _project_session(cfg, project)
    try:
        with transactional(factory, commit=False) as session:
            project_id = _require_project_id(session, project)
            payload = build_structure_context(
                session,
                project_id,
                project_slug=project,
                head_sha=head_sha,
                snapshot_fingerprint=snapshot_fingerprint,
                scope_refs=list(scope_refs),
                dependency_depth=dependency_depth,
                budget_tokens=budget_tokens,
            )
    except StructureProtocolError as exc:
        raise click.ClickException(str(exc)) from exc
    finally:
        engine.dispose()
    print(_json.dumps(payload, ensure_ascii=False, indent=2, default=str))
