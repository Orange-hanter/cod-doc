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
from dataclasses import dataclass
from typing import TYPE_CHECKING

import click

from cod_doc.cli._common import require_project_id_click as _project_id

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from sqlalchemy import Engine
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.agent.adapters.base import LLMAdapter
    from cod_doc.config import Config
    from cod_doc.domain.entities import AssistMessage, AssistSession
    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonObject, JsonValue
    from cod_doc.services.assist_service import GapCard, TurnResult
    from cod_doc.services.assist_service.policy import Caller

#: Кто спрашивает по умолчанию: человек за терминалом (как ``approval``).
_DEFAULT_BY = f"human:{getpass.getuser()}"
_MODES = ("discuss", "generate", "check")
_REV_CHARS = 8
_EXIT_SIGINT = 130
_EXIT_TURN_ERROR = 6  # ход завершён с stopped=error (ошибка внутри хода, не отказ до него)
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


def _emit(payload: Mapping[str, object]) -> None:
    click.echo(_json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _open(cfg: Config, project: str) -> tuple[sessionmaker[Session], Engine]:
    from cod_doc.infra.db import db_for_entry

    entry = cfg.get_project(project)
    if entry is None:
        raise click.ClickException(f"Проект не найден: {project}")
    return db_for_entry(entry)


@contextmanager
def _db(
    ctx: click.Context, project: str
) -> Iterator[tuple[sessionmaker[Session], ProjectId, Config]]:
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
def _txn(
    ctx: click.Context, project: str, as_json: bool, *, commit: bool = False
) -> Iterator[tuple[Session, ProjectId, Config]]:
    """Короткая транзакция под ``_errors``: сессия, ``project_id``, конфиг (по умолчанию читающая)."""
    from cod_doc.infra.db import transactional

    with (
        _errors(as_json),
        _db(ctx, project) as (factory, project_id, cfg),
        transactional(factory, commit=commit) as s,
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


def _payload(m: AssistMessage) -> JsonObject:
    return m.payload if isinstance(m.payload, dict) else {}


def _list(value: JsonValue) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def _objects(value: JsonValue) -> list[JsonObject]:
    return [v for v in _list(value) if isinstance(v, dict)]


def _cited(result: TurnResult) -> set[str]:
    return {
        str(c)
        for m in result.messages
        if m.kind.value == "text" and m.role.value == "agent"
        for b in _objects(_payload(m).get("blocks"))
        for c in _list(b.get("cites"))
    }


def _render_message(m: AssistMessage, hint_session: str) -> None:
    kind, payload = m.kind.value, _payload(m)
    if m.role.value == "user" or kind in ("evidence", "step"):
        return
    if kind == "text":
        for block in _objects(payload.get("blocks")) or [{"text": m.body, "confirmed": True}]:
            mark = "" if block.get("confirmed", True) else "[не подтверждено] "
            click.echo(f"\n{mark}{block['text']}")
    elif kind == "clarify":
        click.echo(f"\n{payload['ask']}")
        click.echo(f"Почему спрашиваю: {payload['why']}")
        for n, option in enumerate(_list(payload["options"]), 1):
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


def _ref_suffix(payload: JsonObject) -> str:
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
        for e in _objects(m.payload)
        if str(e["id"]) in cited
    ]
    if evidence:
        click.echo("\nИсточники:")
        for e in evidence:
            click.echo(f"  {e['id']} {e['ref']} rev={str(e.get('revision') or '-')[:_REV_CHARS]}")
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
    project_id: ProjectId,
    cfg: Config,
    caller: Caller,
    session_id: str | None,
    target: str | None,
) -> bool:
    """Ctrl+C: закрыть активный ход ``cancelled`` (исполнитель мёртв); ``True`` — ход найден."""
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
        return assist_service.abort(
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
    """Ход: ``ask turn <kind>:<ref> "текст"`` или ``ask turn --session AS-012 "текст"``.

    Коды возврата: 0 — ход завершён; 1 — прочая ошибка; 2 — занято (идёт чужой ход);
    3 — бюджет; 4 — нет доступа или ассистент выключен; 5 — LLM недоступна;
    6 — ход завершился ошибкой (stopped=error); 130 — Ctrl+C (ход закрыт как отменённый).
    """
    from cod_doc.services import assist_service, llm_gateway
    from cod_doc.services.assist_service import AssistMode, TargetRef, serialize

    target_arg, text = _split_args(args, session_id)
    repl = not text and reply_to is None and option is None
    if repl and as_json:
        raise click.UsageError("нужен текст: интерактивный режим несовместим с --json")
    if not text and not repl and (reply_to is None or option is None):
        raise click.UsageError("нужен текст (или --reply-to и --option)")
    with _errors(as_json), _db(ctx, project) as (factory, project_id, cfg):
        caller = _caller(by)
        if repl:
            asyncio.run(_repl(factory, project_id, cfg, caller, target_arg, session_id, mode))
            return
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
            # asyncio-задача хода уничтожена: закрыть ход самим, иначе он блокирует сессию
            # до recover_interrupted.
            _cancel_active(factory, project_id, cfg, caller, session_id, target_arg)
            click.echo("ход отменён", err=True)
            raise click.exceptions.Exit(_EXIT_SIGINT) from None
    if not isinstance(result, assist_service.TurnResult):
        raise click.ClickException("ход не завершён")  # wait=True не отдаёт TurnTicket
    if as_json:
        _emit(serialize.turn_result_to_dict(result))
    else:
        _render_result(result)
    if result.stopped is not None and result.stopped.value == "error":
        raise click.exceptions.Exit(_EXIT_TURN_ERROR)


@ask.command("open")
@click.argument("target")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--by", default=None, help="Автор (human:… / agent:…)")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def ask_open(ctx: click.Context, target: str, project: str, by: str | None, as_json: bool) -> None:
    """Открыть сессию предмета без реплики (или вернуть уже открытую)."""
    from cod_doc.services import assist_service
    from cod_doc.services.assist_service import TargetRef

    caller, ref = _caller(by), TargetRef.parse(target)
    with _txn(ctx, project, as_json, commit=True) as (s, project_id, cfg):
        existing = assist_service.list_sessions(
            s, project_id, caller=caller, cfg=cfg, target=ref, status="open", limit=1
        )
        row = assist_service.open(s, project_id, target=ref, caller=caller, cfg=cfg)
    if as_json:
        _emit({"session_id": row.session_id, "created": not existing})
    else:
        click.echo(row.session_id + (" (уже открыта)" if existing else ""))


@ask.command("cancel")
@click.argument("session_id")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--turn", "turn_no", type=int, default=None, help="Номер хода; по умолчанию активный")
@click.option("--by", default=None, help="Автор (human:… / agent:…)")
@click.pass_context
def ask_cancel(
    ctx: click.Context, session_id: str, project: str, turn_no: int | None, by: str | None
) -> None:
    """Отменить ход сессии (без ``--turn`` — активный)."""
    from cod_doc.services import assist_service

    caller = _caller(by)
    with _txn(ctx, project, False, commit=True) as (s, project_id, cfg):
        if turn_no is None:
            view = assist_service.get(s, project_id, session_id, caller=caller, cfg=cfg)
            if view.active_turn is None:
                raise click.ClickException("активного хода нет")
            turn_no = view.active_turn.turn_no
        done = assist_service.cancel(s, project_id, session_id, turn_no, caller=caller, cfg=cfg)
    click.echo(f"ход {turn_no}: " + ("отмена запрошена" if done else "уже завершён"))


async def _close_session(
    factory: sessionmaker[Session],
    project_id: ProjectId,
    cfg: Config,
    caller: Caller,
    session_id: str,
    adapter: LLMAdapter | None,
) -> AssistSession:
    """Итог моделью (если есть адаптер; иначе или при отказе — детерминированный) и закрытие."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import assist_service

    summary = None
    if adapter is not None:
        summary = await assist_service.summarize(
            factory, project_id, session_id, caller=caller, adapter=adapter, cfg=cfg
        )

    def close() -> AssistSession:
        with transactional(factory) as s:
            return assist_service.close(
                s, project_id, session_id, caller=caller, cfg=cfg, summary=summary
            )

    return await asyncio.to_thread(close)


@ask.command("close")
@click.argument("session_id")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--no-summarize", is_flag=True, default=False, help="Итог без вызова модели")
@click.option("--by", default=None, help="Автор (human:… / agent:…)")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def ask_close(
    ctx: click.Context,
    session_id: str,
    project: str,
    no_summarize: bool,
    by: str | None,
    as_json: bool,
) -> None:
    """Закрыть сессию: итог моделью lite или детерминированный."""
    from cod_doc.services import llm_gateway
    from cod_doc.services.assist_service import serialize

    with _errors(as_json), _db(ctx, project) as (factory, project_id, cfg):
        adapter = None
        if not no_summarize:
            try:
                adapter = llm_gateway.adapter_from_config(cfg)
            except llm_gateway.LLMUnavailableError:
                click.echo("LLM не настроен: итог собран без модели", err=True)
        row = asyncio.run(
            _close_session(factory, project_id, cfg, _caller(by), session_id, adapter)
        )
    if as_json:
        _emit(serialize.session_to_dict(row))
    else:
        click.echo(f"{row.session_id} закрыта: {row.summary}")


@ask.command("context")
@click.argument("session_id")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--add", "add", multiple=True, help="Приложить источник (kind:ref)")
@click.option("--remove", "remove", multiple=True, help="Снять источник (kind:ref)")
@click.option("--by", default=None, help="Автор (human:… / agent:…)")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def ask_context(
    ctx: click.Context,
    session_id: str,
    project: str,
    add: tuple[str, ...],
    remove: tuple[str, ...],
    by: str | None,
    as_json: bool,
) -> None:
    """Чипы контекста сессии: добавить, снять, показать итоговый список."""
    from cod_doc.services import assist_service
    from cod_doc.services.assist_service import serialize

    with _txn(ctx, project, as_json, commit=True) as (s, project_id, cfg):
        try:
            items = assist_service.context_set(
                s, project_id, session_id, caller=_caller(by), cfg=cfg, add=add, remove=remove
            )
        except ValueError as exc:  # чипа нет / предмет снять нельзя / лимит
            raise click.ClickException(str(exc)) from None
        chips = [serialize.context_item_to_dict(i) for i in items]
    if as_json:
        _emit({"context": chips})
        return
    for c in chips:
        click.echo(f"{c['ref']}  {c['source']}" + ("  (снят)" if c["excluded"] else ""))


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

    with _txn(ctx, project, as_json) as (s, project_id, cfg):
        policy.authorize(s, project_id, caller=_caller(by), action="gaps", cfg=cfg)
        card = assist_service.gaps(s, project_id, TargetRef.parse(target))
    if as_json:
        _emit(serialize.gap_card_to_dict(card))
    else:
        _print_gaps(card)


def _print_gaps(card: GapCard) -> None:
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

    with _txn(ctx, project, as_json) as (s, project_id, cfg):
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

    with _txn(ctx, project, as_json) as (s, project_id, cfg):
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
    from cod_doc.services.assist_service import policy, serialize

    with _txn(ctx, project, as_json) as (s, project_id, cfg):
        row = policy.policy_get(s, project_id, cfg=cfg)
        limits = serialize.limits_to_dict(policy.effective_limits(row, cfg, weak_role=False))
    data: serialize.PolicyPayload = {**serialize.policy_to_dict(row), "limits": limits}
    if as_json:
        _emit(data)
        return
    click.echo(f"уровень: {data['effective_level']} (в проекте: {data['access_level']})")
    for name, value in limits.items():
        click.echo(f"{name}: {value}")


def _limit_option(
    ctx: click.Context, param: click.Parameter, value: str | None
) -> int | str | None:
    """Целое > 0 или ``default`` (сброс на значение узла); нет опции — ``None``."""
    if value is None or value == "default":
        return value
    if not value.isdigit() or int(value) <= 0:
        raise click.BadParameter(f"{value!r}: нужно положительное целое или default")
    return int(value)


@ask_policy.command("set")
@click.option("--project", "-p", required=True, help="Слаг проекта")
@click.option("--level", type=click.Choice(["off", "read", "draft"]), default=None)
@click.option("--tokens-per-turn", callback=_limit_option, default=None)
@click.option("--tokens-per-day", callback=_limit_option, default=None)
@click.option("--tokens-per-member-day", callback=_limit_option, default=None)
@click.option("--by", default=None, help="Автор (human:… / agent:…)")
@click.option("--json", "as_json", is_flag=True, default=False)
@click.pass_context
def ask_policy_set(
    ctx: click.Context,
    project: str,
    level: str | None,
    tokens_per_turn: int | str | None,
    tokens_per_day: int | str | None,
    tokens_per_member_day: int | str | None,
    by: str | None,
    as_json: bool,
) -> None:
    """Сменить уровень и лимиты токенов (admin); ``default`` сбрасывает лимит на значение узла."""
    from cod_doc.services import assist_service
    from cod_doc.services.assist_service import AssistAccessLevel, policy, serialize

    def limit(value: int | str | None) -> int | policy.Unset | None:
        if value is None:
            return policy.UNSET  # опции нет — не менять
        return None if value == "default" else int(value)

    with _txn(ctx, project, as_json, commit=True) as (s, project_id, cfg):
        row = assist_service.policy_set(
            s, project_id, caller=_caller(by),
            access_level=AssistAccessLevel(level) if level else None,
            tokens_per_turn=limit(tokens_per_turn),
            tokens_per_day=limit(tokens_per_day),
            tokens_per_member_day=limit(tokens_per_member_day),
            cfg=cfg,
        )  # fmt: skip
        data = serialize.policy_to_dict(row)
    if as_json:
        _emit(data)
    else:
        click.echo(f"уровень: {data['effective_level']} (в проекте: {data['access_level']})")


# --- интерактивный режим -----------------------------------------------------------------

_TERMINAL = ("assist_disabled", "assist_llm_unavailable", "assist_session_closed")


@dataclass
class _ReplState:
    mode: str
    session_id: str | None
    target: str | None
    clarify: tuple[int, list[str]] | None = None  # (seq уточнения, варианты)


def _remember(state: _ReplState, result: TurnResult) -> None:
    state.session_id = result.session_id
    clarify = next((m for m in reversed(result.messages) if m.kind.value == "clarify"), None)
    asked = clarify is not None and result.stopped is not None and result.stopped.value == "clarify"
    state.clarify = (
        (clarify.seq, [str(o) for o in _list(_payload(clarify).get("options"))])
        if clarify and asked
        else None
    )


def _target_of(
    factory: sessionmaker[Session],
    project_id: ProjectId,
    cfg: Config,
    caller: Caller,
    state: _ReplState,
) -> str:
    """Предмет REPL: аргумент команды или предмет сессии."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import assist_service

    if state.target:
        return state.target
    if state.session_id is None:
        raise click.UsageError("предмет неизвестен")
    with transactional(factory, commit=False) as s:
        head = assist_service.get(s, project_id, state.session_id, caller=caller, cfg=cfg).session
    return f"{head.target_kind.value}:{head.target_ref}"


async def _say(
    line: str,
    state: _ReplState,
    factory: sessionmaker[Session],
    project_id: ProjectId,
    cfg: Config,
    caller: Caller,
    adapter: LLMAdapter,
) -> None:
    """Один ход: число из диапазона вариантов — выбор, иначе свободный текст."""
    from cod_doc.services import assist_service
    from cod_doc.services.assist_service import AssistMode, TargetRef

    text, reply_to, option = line, None, None
    if state.clarify is not None:
        reply_to, options = state.clarify
        if line.isdigit() and 1 <= int(line) <= len(options):
            option, text = int(line), options[int(line) - 1]
    target = TargetRef.parse(state.target) if state.target and not state.session_id else None
    result = await assist_service.turn(
        factory, project_id, text=text, mode=AssistMode(state.mode), caller=caller,
        session_id=state.session_id, target=target, reply_to=reply_to, option=option,
        adapter=adapter, cfg=cfg,
    )  # fmt: skip
    if not isinstance(result, assist_service.TurnResult):
        raise click.ClickException("ход не завершён")
    _remember(state, result)
    _render_result(result)


async def _command(
    line: str,
    state: _ReplState,
    factory: sessionmaker[Session],
    project_id: ProjectId,
    cfg: Config,
    caller: Caller,
    adapter: LLMAdapter,
) -> bool:
    """Команда REPL; ``True`` — выйти."""
    from cod_doc.infra.db import transactional
    from cod_doc.services import assist_service
    from cod_doc.services.assist_service import TargetRef

    name, _, arg = line.partition(" ")
    if name == "/quit":
        return True
    if name == "/mode" and arg.strip() in _MODES:
        state.mode = arg.strip()
        click.echo(f"режим: {state.mode}")
    elif name == "/gaps":
        target = TargetRef.parse(_target_of(factory, project_id, cfg, caller, state))
        with transactional(factory, commit=False) as s:
            _print_gaps(assist_service.gaps(s, project_id, target))
    elif name == "/close":
        if state.session_id is None:
            click.echo("сессии ещё нет")
            return False
        row = await _close_session(factory, project_id, cfg, caller, state.session_id, adapter)
        click.echo(f"{row.session_id} закрыта: {row.summary}")
        return True
    else:
        click.echo("команды: /mode discuss|generate|check, /gaps, /close, /quit")
    return False


async def _repl(
    factory: sessionmaker[Session],
    project_id: ProjectId,
    cfg: Config,
    caller: Caller,
    target: str | None,
    session_id: str | None,
    mode: str,
) -> None:
    from cod_doc.services import llm_gateway
    from cod_doc.services.assist_service import AssistError

    adapter = llm_gateway.adapter_from_config(cfg)  # один адаптер на цикл событий REPL
    state = _ReplState(mode, session_id, target)
    while True:
        try:
            line = click.prompt("ask", prompt_suffix="> ", default="", show_default=False).strip()
        except click.Abort:  # EOF
            click.echo()
            return
        if not line:
            continue
        try:
            if not line.startswith("/"):
                await _say(line, state, factory, project_id, cfg, caller, adapter)
            elif await _command(line, state, factory, project_id, cfg, caller, adapter):
                return
        except asyncio.CancelledError:  # Ctrl+C: asyncio.run отменяет главную задачу
            _cancel_active(factory, project_id, cfg, caller, state.session_id, state.target)
            click.echo("ход отменён")
            task = asyncio.current_task()
            if task is not None:
                task.uncancel()
        except (AssistError, llm_gateway.LLMUnavailableError) as exc:
            code, message, exit_code = _failure(exc)
            click.echo(f"Ошибка: {message}", err=True)
            if code in _TERMINAL:
                raise click.exceptions.Exit(exit_code) from None
