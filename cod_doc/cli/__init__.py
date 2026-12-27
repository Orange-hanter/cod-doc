"""
CLI точка входа: cod-doc [команды]

cod-doc tui              — запустить TUI (wizard + dashboard)
cod-doc wizard           — запустить только wizard настройки
cod-doc project add      — добавить проект
cod-doc project list     — список проектов
cod-doc project init     — инициализировать .cod-doc/ в проекте
cod-doc hub init         — создать/мигрировать глобальную hub-БД
cod-doc agent run        — запустить агент для проекта
cod-doc serve            — запустить REST API сервер
cod-doc mcp              — MCP stdio/HTTP; --profile same as cod-doc-mcp
cod-doc hash calc        — вычислить хэш файла
cod-doc hash update      — обновить хэши в MASTER.md
cod-doc task list        — список задач
cod-doc task show        — детали задачи
cod-doc task create      — создать задачу
cod-doc task status      — обновить статус задачи
cod-doc task complete    — завершить задачу
cod-doc plan show        — прогресс плана
cod-doc plan ready       — готовые задачи
cod-doc audit            — проверка frontmatter + дрейфа (FM-*/DR-*)
cod-doc plan audit       — аудит плана
cod-doc plan export      — экспорт markdown
cod-doc plan critical-path — критический путь
cod-doc plan forward     — цепочка prerequisites
cod-doc plan reverse     — цепочка dependents
cod-doc plan move        — переставить план в очереди проекта
cod-doc roadmap show     — порядок работ проекта и прогноз (не сроки)
cod-doc queue list|move|hints
                           — единая очередь: истории, планы RFC, поддержка
cod-doc flow rebuild-metrics — пересчёт task_metrics из журнала переходов
cod-doc task checkout    — взять задачу в работу (pending → in-progress)
cod-doc task release     — снять замок с задачи
cod-doc story list       — список историй
cod-doc story show       — детали истории
cod-doc story create     — создать историю
cod-doc story status     — обновить статус истории
cod-doc story add-criterion — добавить критерий приёмки
cod-doc story set-criterion — отметить критерий выполненным
cod-doc story section add|list — секции (продуктовые модули)
cod-doc story set-section — привязать историю к секции
cod-doc story link       — связать историю с задачей/документом
cod-doc story coverage   — покрытие истории
cod-doc story personas   — исполнители и адресаты истории
cod-doc doc list         — список документов
cod-doc doc show         — детали документа
cod-doc doc create       — создать документ
cod-doc doc rename       — переименовать документ
cod-doc doc delete       — удалить документ из БД
cod-doc doc body         — показать тело документа
cod-doc doc export       — экспортировать на диск
cod-doc doc drift        — проверить дрейф проекции
cod-doc doc import       — импортировать из файла
cod-doc link list        — список ссылок документа
cod-doc link sync        — синхронизировать ссылки секции
cod-doc link verify      — проверить ссылки секции
cod-doc revision list    — история ревизий сущности
cod-doc revision show    — детали ревизии
cod-doc revision revert  — откатить ревизию
cod-doc activity summary — агрегаты журнала событий
cod-doc ingest structure — принять structure facts/assessment snapshot
cod-doc obligation export — экспортировать obligations_export.v1
cod-doc structure latest|get|drift|triage|entities|contracts|scenarios
cod-doc ctx structure     — pinned SHA structure_context
cod-doc scenario new|list|show|update|retire|steps|link|unlink|export|coverage
cod-doc question new|list|show|edit|resolve|drop|reopen|option|link|unlink|verify|import
cod-doc persona list|show|create|update|merge|delete — справочник ролей (RFC 42)
cod-doc milestone list|create|update|delete — вехи: горизонт и обязательные истории
cod-doc release list|record|delete — выкаченные версии: дата и состав
cod-doc rel add|rm|ls|types|type define|type deprecate|verify — граф связей (RFC 39)
cod-doc approval list|show|approve|deny|cancel
cod-doc remote add|list|remove — remotes проекта (RFC 29 §10.8)
cod-doc fetch|pull|push  — синхронизация с remote
cod-doc sync status|log|verify — состояние синхронизации, дайджест
cod-doc access init|status — хранилище доступа сервера (RFC 29 §3.8)
cod-doc member add|list|remove — роли в проектах
cod-doc token create|list|revoke — Bearer-токены (показ один раз)
cod-doc actor agent|disable — агенты людей, отключение

cod-doc import docs      — импорт .md/.rst/.txt из репо как Documents
cod-doc import legacy-tasks — миграция .cod-doc/tasks.yaml в DB
cod-doc import all       — оба пайплайна подряд
cod-doc ingest <adapter> — ingest внешних находок (ai_review, zairgrush_*)
cod-doc ctx docs           — контекст: документы проекта
cod-doc ctx drift          — контекст: дрейф проекций проекта
cod-doc ctx search         — контекст: поиск по проекту
cod-doc finding stability — Jaccard-стабильность находок по SHA
cod-doc routine list       — список рутин с последним запуском
cod-doc routine tick       — один тик планировщика (для OS cron/launchd)
cod-doc routine run        — ручной запуск рутины по имени
cod-doc embed status       — провайдер эмбеддингов: резолв ключа и состояние индекса
cod-doc embed probe        — живой вызов эмбеддера (размерность, цена, задержка)
cod-doc embed models       — каталог моделей эмбеддингов провайдера
cod-doc embed reset        — удалить векторную коллекцию (смена модели)
cod-doc models refresh     — обновить список LLM-моделей у провайдера
cod-doc models list        — последний полученный список
cod-doc completion zsh     — напечатать zsh-completion (установка — scripts/)
cod-doc update             — самообновление установки (алиас upgrade): рантайм,
                             схема, сервисы, починка состояния проектов
cod-doc runtime status|version|restart|rollback|build|install|uninstall|render
                           — пиннованный рантайм и демоны launchd
"""

from __future__ import annotations

import click

from cod_doc.cli.activity import activity
from cod_doc.cli.adr import adr
from cod_doc.cli.approval import approval
from cod_doc.cli.ask import ask
from cod_doc.cli.cmd_access import access, actor, member, oidc, token
from cod_doc.cli.cmd_adapter import adapter
from cod_doc.cli.cmd_agent import agent
from cod_doc.cli.cmd_audit import audit
from cod_doc.cli.cmd_ctx import ctx
from cod_doc.cli.cmd_embed import embed
from cod_doc.cli.cmd_finding import finding
from cod_doc.cli.cmd_flow import flow
from cod_doc.cli.cmd_hash import hash
from cod_doc.cli.cmd_hub import hub
from cod_doc.cli.cmd_import import import_cmd
from cod_doc.cli.cmd_ingest import ingest
from cod_doc.cli.cmd_models import models
from cod_doc.cli.cmd_project import project
from cod_doc.cli.cmd_queue import queue
from cod_doc.cli.cmd_reindex import reindex
from cod_doc.cli.cmd_roadmap import roadmap
from cod_doc.cli.cmd_runtime import runtime
from cod_doc.cli.cmd_search import search as search_cmd
from cod_doc.cli.cmd_serve import mcp_server, serve
from cod_doc.cli.cmd_sync import clone, fetch, pull, push, remote, sync
from cod_doc.cli.cmd_tui import tui, wizard
from cod_doc.cli.cmd_update import update
from cod_doc.cli.completion.cmd import completion
from cod_doc.cli.doc import doc
from cod_doc.cli.link import link
from cod_doc.cli.milestone import milestone
from cod_doc.cli.obligation import obligation
from cod_doc.cli.persona import persona
from cod_doc.cli.plan import plan
from cod_doc.cli.question import question
from cod_doc.cli.rel import rel
from cod_doc.cli.release import release
from cod_doc.cli.revision import revision
from cod_doc.cli.routine import routine
from cod_doc.cli.scenario import scenario
from cod_doc.cli.story import story
from cod_doc.cli.structure import structure
from cod_doc.cli.task import task
from cod_doc.config import Config
from cod_doc.logging_config import setup_logging


class _Main(click.Group):
    """Корневая группа: переезд проекта — понятная ошибка, а не трейсбек."""

    def invoke(self, ctx: click.Context) -> object:
        from cod_doc.config import ProjectMovedError

        try:
            return super().invoke(ctx)
        except ProjectMovedError as exc:
            raise click.ClickException(str(exc)) from exc


@click.group(cls=_Main)
# Версия выводится из git (setuptools-scm) и живёт в метаданных дистрибутива.
# На машине одновременно стоят несколько сборок cod-doc — репозиторный venv,
# пиннованный рантайм демонов, uv-tool в PATH; без этого флага ответить
# «какая из них у меня сейчас в руках» было нечем.
@click.version_option(package_name="cod-doc", prog_name="cod-doc")
@click.option("--log-level", default=None, envvar="LOG_LEVEL", help="DEBUG|INFO|WARNING|ERROR")
@click.option("--log-format", default=None, envvar="LOG_FORMAT", help="text|json")
@click.pass_context
def main(ctx: click.Context, log_level: str | None, log_format: str | None) -> None:
    """🧭 COD-DOC — Context Orchestrator for Documentation."""
    setup_logging(level=log_level, fmt=log_format)
    ctx.ensure_object(dict)
    ctx.obj["config"] = Config.load()
    if ctx.invoked_subcommand not in _NO_DB_GROUPS:
        # SVC-007: подписчики событий документов — до первой записи. Здесь, а
        # не на импорте: импорт тянет SQLAlchemy (~220 мс), а `import cod_doc.cli`
        # обязан оставаться лёгким (ADO-179).
        from cod_doc.services import event_wiring

        event_wiring.install()


#: Группы, которые не трогают БД проектов и не должны тянуть services:
#: `runtime` работает и тогда, когда сборка services сломана (граница свапа
#: рантайма, ADO-192), `completion` печатает готовый файл.
_NO_DB_GROUPS = frozenset({"runtime", "completion"})


# Регистрация подкоманд
main.add_command(tui)
main.add_command(wizard)
main.add_command(project)
main.add_command(hub)
main.add_command(agent)
main.add_command(hash)
main.add_command(serve)
main.add_command(mcp_server)
main.add_command(task)
main.add_command(plan)
main.add_command(roadmap)
main.add_command(queue)
main.add_command(flow)
main.add_command(story)
main.add_command(persona)
main.add_command(release)
main.add_command(milestone)
main.add_command(scenario)
main.add_command(question)
main.add_command(rel)
main.add_command(approval)
main.add_command(ask)
main.add_command(doc)
main.add_command(link)
main.add_command(revision)
main.add_command(activity)
main.add_command(routine)
main.add_command(audit)
main.add_command(import_cmd)
main.add_command(ingest)
main.add_command(ctx)
main.add_command(finding)
main.add_command(obligation)
main.add_command(structure)
main.add_command(adapter)
main.add_command(adr)
main.add_command(embed)
main.add_command(models)
main.add_command(reindex)
main.add_command(search_cmd)
main.add_command(completion)
main.add_command(runtime)
main.add_command(remote)
main.add_command(clone)
main.add_command(fetch)
main.add_command(pull)
main.add_command(push)
main.add_command(access)
main.add_command(member)
main.add_command(token)
main.add_command(actor)
main.add_command(oidc)
main.add_command(sync)
main.add_command(update)
# Тот же объект под вторым именем: `upgrade` — привычка из
# `cod-doc-services.sh upgrade`, и разводить две команды с одним поведением
# значит обречь их разъехаться.
main.add_command(update, name="upgrade")


if __name__ == "__main__":
    main()
