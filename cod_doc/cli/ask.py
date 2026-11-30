"""CLI ассистента страницы: ``ask turn|gaps|show|list|policy`` (RFC 37 §17, ASI-028).

Каноническая команда хода — ``ask turn``; ``ask <kind>:<ref> "…"`` — сокращение
(``_AskGroup.resolve_command``): позиционный аргумент группы с подкомандами click
разбирал бы как имя команды. Все импорты ``cod_doc.services``/``infra`` — в телах
команд (ADO-179).
"""

from __future__ import annotations

import asyncio
import getpass
import json as _json
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import click

from cod_doc.cli._common import require_project_id_click as _project_id

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.config import Config
    from cod_doc.domain.entities import AssistMessage
    from cod_doc.services.assist_service import TurnResult
    from cod_doc.services.assist_service.policy import Caller

#: Кто спрашивает по умолчанию: человек за терминалом (как ``approval``).
_DEFAULT_BY = f"human:{getpass.getuser()}"
_MODES = ("discuss", "generate", "check")
_REV_CHARS = 8
_EXIT_SIGINT = 130
#: Код возврата по коду ошибки сервиса; прочее — 1.
_EXIT_CODES = {
    "assist_busy": 2,
    "assist_budget": 3,
    "assist_access": 4,
    "assist_disabled": 4,
    "assist_llm_unavailable": 5,
}


class _AskGroup(click.Group):
    """``ask question:Q-1 "…"`` ≡ ``ask turn question:Q-1 "…"``."""

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        if args and args[0] not in self.commands and not args[0].startswith("-"):
            args = ["turn", *args]
        return super().resolve_command(ctx, args)


def _emit(payload: dict[str, Any]) -> None:
    click.echo(_json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _open(cfg: Config, project: str) -> tuple[sessionmaker[Session], Engine]:
    from cod_doc.infra.db import db_for_entry

    entry = cfg.get_project(project)
    if entry is None:
        raise click.ClickException(f"Проект не найден: {project}")
    return db_for_entry(entry)


@contextmanager
def _db(ctx: click.Context, project: str) -> Iterator[tuple[sessionmaker[Session], int, Config]]:
    from cod_doc.infra.db import transactional

    cfg: Config = ctx.obj["config"]
    factory, engine = _open(cfg, project)
    try:
        with transactional(factory, commit=False) as session:
            project_id = _project_id(session, project)
        yield factory, project_id, cfg
    finally:
        engine.dispose()


@contextmanager
def _read(ctx: click.Context, project: str, as_json: bool) -> Iterator[tuple[Session, int, Config]]:
    """Короткая читающая транзакция под ``_errors``: сессия, ``project_id``, конфиг."""
    from cod_doc.infra.db import transactional

    with (
        _errors(as_json),
        _db(ctx, project) as (factory, project_id, cfg),
        transactional(factory, commit=False) as s,
    ):
        yield s, project_id, cfg


def _caller(by: str | None) -> Caller:
    from cod_doc.services.assist_service import policy

    return policy.caller_from_request(by or _DEFAULT_BY)


def _failure(exc: Exception) -> tuple[str, str, int]:
    """(code, текст, код возврата) для ошибки ассистента."""
    from cod_doc.services.assist_service import AssistBudgetError, AssistBusyError

    code = getattr(exc, "code", "assist_llm_unavailable")  # ошибка шлюза — тот же смысл
    text = str(exc)
    if isinstance(exc, AssistBusyError):
        text = f"идёт ход участника {exc.requested_by} (№{exc.turn_no})"
    elif isinstance(exc, AssistBudgetError) and exc.resets_at is not None:
        text = f"{exc}; лимит сбросится {exc.resets_at.isoformat()}"
    return code, text, _EXIT_CODES.get(code, 1)


@contextmanager
def _errors(as_json: bool) -> Iterator[None]:
    """Ошибки ассистента → код возврата по таблице; в ``--json`` — объект ошибки в stdout."""
    from cod_doc.services.assist_service import AssistError
    from cod_doc.services.llm_gateway import LLMUnavailableError

    try:
        yield
    except (AssistError, LLMUnavailableError) as exc:
        code, text, exit_code = _failure(exc)
        if as_json:
            _emit({"ok": False, "error": {"code": code, "message": text}})
        else:
            click.echo(f"Ошибка: {text}", err=True)
        raise click.exceptions.Exit(exit_code) from None


# --- вывод -------------------------------------------------------------------------------


def _payload(m: AssistMessage) -> dict[str, Any]:
    return m.payload if isinstance(m.payload, dict) else {}


def _evidence_items(m: AssistMessage) -> list[dict[str, Any]]:
    return m.payload if isinstance(m.payload, list) else []


def _cited(result: TurnResult) -> set[str]:
    return {
        c
        for m in result.messages
        if m.kind.value == "text" and m.role.value == "agent"
        for b in _payload(m).get("blocks", [])
        for c in b.get("cites", [])
    }


def _render_message(m: AssistMessage, hint_session: str) -> None:
    kind, payload = m.kind.value, _payload(m)
    if m.role.value == "user" or kind in ("evidence", "step"):
        return
    if kind == "text":
        for block in payload.get("blocks") or [{"text": m.body, "confirmed": True}]:
            mark = "" if block.get("confirmed", True) else "[не подтверждено] "
            click.echo(f"\n{mark}{block['text']}")
    elif kind == "clarify":
        click.echo(f"\n{payload['ask']}")
        click.echo(f"Почему спрашиваю: {payload['why']}")
        for n, option in enumerate(payload["options"], 1):
            click.echo(f"  {n}. {option}")
        click.echo(
            f"Ответ: cod-doc ask turn --session {hint_session} --reply-to {m.seq} --option N"
        )
    elif kind == "remark":
        click.echo(f"\nЗамечание [{payload['severity']}] {m.body}" + _ref_suffix(payload))
    elif kind == "error":
        retry = "можно повторить" if payload.get("retryable") else "повтор не поможет"
        click.echo(f"\nОшибка {payload.get('code')}: {m.body} ({retry})")
    else:
        click.echo(f"\n{m.body}")


def _ref_suffix(payload: dict[str, Any]) -> str:
    return f" ({payload['ref']})" if payload.get("ref") else ""


def _render_result(result: TurnResult) -> None:
    stopped = result.stopped.value if result.stopped else "идёт"
    click.echo(f"{result.session_id} · ход {result.turn_no} · {result.mode.value} · {stopped}")
    for m in result.messages:
        _render_message(m, result.session_id)
    cited = _cited(result)
    evidence = [
        e
        for m in result.messages
        if m.kind.value == "evidence"
        for e in _evidence_items(m)
        if e["id"] in cited
    ]
    if evidence:
        click.echo("\nИсточники:")
        for e in evidence:
            click.echo(f"  {e['id']} {e['ref']} rev={(e.get('revision') or '-')[:_REV_CHARS]}")
    left = result.budget_left
    unlimited = "без лимита"
    click.echo(
        f"\nтокены: {result.tokens_in}/{result.tokens_out} · остаток: "
        f"участник {unlimited if left.member is None else left.member}, "
        f"проект {unlimited if left.project is None else left.project}"
    )


# --- команды -----------------------------------------------------------------------------


@click.group(cls=_AskGroup)
def ask() -> None:
    """Ассистент страницы: вопрос по предмету, пробелы, сессии, политика.

    Сокращение: ``cod-doc ask question:Q-012 "что решено?" -p SLUG`` ≡ ``ask turn``.
    """


def _split_args(args: tuple[str, ...], session_id: str | None) -> tuple[str | None, str]:
    """``(предмет, текст)``: при ``--session`` все слова — текст, иначе первое — предмет."""
    if session_id is not None:
        return None, " ".join(args)
    if not args:
        raise click.UsageError("нужен предмет (<kind>:<ref>) или --session")
    return args[0], " ".join(args[1:])


def _cancel_active(
    factory: sessionmaker[Session],
    project_id: int,
    cfg: Config,
    caller: Caller,
    session_id: str | None,
    target: str | None,
) -> bool:
    """Ctrl+C: поднять ``cancel_requested`` активному ходу; ``True`` — ход найден."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import assist_service
    from cod_doc.services.assist_service import TargetRef

    with transactional(factory) as s:
        if session_id is None and target is not None:
            found = assist_service.list_sessions(
                s, project_id, caller=caller, cfg=cfg, target=TargetRef.parse(target),
                status="open", limit=1,
            )  # fmt: skip
            session_id = found[0].session_id if found else None
        if session_id is None:
            return False
        active = assist_service.get(s, project_id, session_id, caller=caller, cfg=cfg).active_turn
        if active is None:
            return False
        return assist_service.cancel(
            s, project_id, session_id, active.turn_no, caller=caller, cfg=cfg
        )


@ask.command("turn")
@click.argument("args", nargs=-1)
@click.option("--session", "session_id", default=None, help="Продолжить сессию (AS-012)")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--mode", type=click.Choice(_MODES), default="discuss", show_default=True)
@click.option("--reply-to", type=int, default=None, help="seq реплики-уточнения")
@click.option("--option", "option", type=int, default=None, help="Номер выбранного варианта")
@click.option(
    "--by", default=None, help="Автор (human:… / agent:…); по умолчанию — пользователь ОС"
)
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def ask_turn(
    ctx: click.Context,
    args: tuple[str, ...],
    session_id: str | None,
    project: str,
    mode: str,
    reply_to: int | None,
    option: int | None,
    by: str | None,
    as_json: bool,
) -> None:
    """Ход: ``ask turn <kind>:<ref> "текст"`` или ``ask turn --session AS-012 "текст"``."""
    from cod_doc.services import assist_service, llm_gateway
    from cod_doc.services.assist_service import AssistMode, TargetRef, serialize

    target_arg, text = _split_args(args, session_id)
    if not text and (reply_to is None or option is None):
        raise click.UsageError("нужен текст (или --reply-to и --option)")
    with _errors(as_json), _db(ctx, project) as (factory, project_id, cfg):
        caller = _caller(by)
        adapter = llm_gateway.adapter_from_config(cfg)
        try:
            result = asyncio.run(
                assist_service.turn(
                    factory,
                    project_id,
                    text=text,
                    mode=AssistMode(mode),
                    caller=caller,
                    session_id=session_id,
                    target=TargetRef.parse(target_arg) if target_arg else None,
                    reply_to=reply_to,
                    option=option,
                    adapter=adapter,
                    cfg=cfg,
                )
            )
        except KeyboardInterrupt:
            # shortcut: ход брошен посреди работы, флаг увидит только heartbeat-восстановление
            # (recover_interrupted, ~heartbeat_stale_s); аккуратная отмена через сигнал — позже.
            _cancel_active(factory, project_id, cfg, caller, session_id, target_arg)
            click.echo("ход отменён", err=True)
            raise click.exceptions.Exit(_EXIT_SIGINT) from None
    if not isinstance(result, assist_service.TurnResult):
        raise click.ClickException("ход не завершён")  # wait=True не отдаёт TurnTicket
    if as_json:
        _emit(serialize.turn_result_to_dict(result))
    else:
        _render_result(result)


@ask.command("gaps")
@click.argument("target")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--by", default=None, help="Автор (human:… / agent:…)")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def ask_gaps(ctx: click.Context, target: str, project: str, by: str | None, as_json: bool) -> None:
    """Карточка пробелов предмета (правила, без LLM)."""
    from cod_doc.services import assist_service
    from cod_doc.services.assist_service import TargetRef, policy, serialize

    with _read(ctx, project, as_json) as (s, project_id, cfg):
        policy.authorize(s, project_id, caller=_caller(by), action="gaps", cfg=cfg)
        card = assist_service.gaps(s, project_id, TargetRef.parse(target))
    if as_json:
        _emit(serialize.gap_card_to_dict(card))
        return
    if not card.gaps:
        click.echo("Пробелов нет.")
    for g in card.gaps:
        click.echo(f"[{g.severity}] {g.rule}: {g.text}" + (f" ({g.ref})" if g.ref else ""))


@ask.command("show")
@click.argument("session_id")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--steps", is_flag=True, default=False, help="Показать и реплики step")
@click.option("--after", "after_seq", type=int, default=0, help="Только реплики после seq")
@click.option("--by", default=None, help="Автор (human:… / agent:…)")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def ask_show(
    ctx: click.Context,
    session_id: str,
    project: str,
    steps: bool,
    after_seq: int,
    by: str | None,
    as_json: bool,
) -> None:
    """Тред сессии."""
    from cod_doc.services import assist_service
    from cod_doc.services.assist_service import serialize

    with _read(ctx, project, as_json) as (s, project_id, cfg):
        view = assist_service.get(
            s, project_id, session_id, caller=_caller(by), cfg=cfg, after_seq=after_seq,
            include_steps=steps,
        )  # fmt: skip
        payload = serialize.view_to_dict(view)
    if as_json:
        _emit(payload)
        return
    head = view.session
    click.echo(
        f"{head.session_id} · {head.target_kind.value}:{head.target_ref} · {head.status.value}"
    )
    for m in view.messages:
        click.echo(f"#{m.seq} {m.role.value}/{m.kind.value} {m.author}: {m.body}")


@ask.command("list")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--target", default=None, help="Предмет <kind>:<ref>")
@click.option("--status", type=click.Choice(["open", "closed", "abandoned"]), default=None)
@click.option("--limit", type=int, default=20, show_default=True)
@click.option("--by", default=None, help="Автор (human:… / agent:…)")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def ask_list(
    ctx: click.Context,
    project: str,
    target: str | None,
    status: str | None,
    limit: int,
    by: str | None,
    as_json: bool,
) -> None:
    """Сессии проекта (свежие сверху)."""
    from cod_doc.services import assist_service
    from cod_doc.services.assist_service import TargetRef, serialize

    with _read(ctx, project, as_json) as (s, project_id, cfg):
        found = assist_service.list_sessions(
            s, project_id, caller=_caller(by), cfg=cfg, limit=limit, status=status,
            target=TargetRef.parse(target) if target else None,
        )  # fmt: skip
        rows = [serialize.session_to_dict(x) for x in found]
    if as_json:
        _emit({"sessions": rows})
        return
    for r in rows:
        click.echo(
            f"{r['session_id']}  {r['status']:<9} {r['target_kind']}:{r['target_ref']}  {r['title']}"
        )


@ask.group("policy")
def ask_policy() -> None:
    """Политика ассистента проекта."""


@ask_policy.command("show")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def ask_policy_show(ctx: click.Context, project: str, as_json: bool) -> None:
    """Действующий уровень и лимиты токенов."""
    from dataclasses import asdict

    from cod_doc.services.assist_service import policy, serialize

    with _read(ctx, project, as_json) as (s, project_id, cfg):
        row = policy.policy_get(s, project_id, cfg=cfg)
        limits = asdict(policy.effective_limits(row, cfg, weak_role=False))
    data = serialize.policy_to_dict(row) | {"limits": limits}
    if as_json:
        _emit(data)
        return
    click.echo(f"уровень: {data['effective_level']} (в проекте: {data['access_level']})")
    for name, value in limits.items():
        click.echo(f"{name}: {value}")
