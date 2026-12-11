#!/usr/bin/env python3
"""ASI-048 / RFC 37 §19 — стенд браузерных проверок ассистента со ScriptedAdapter.

Три команды (``--help`` у каждой):

* ``init`` — каталог стенда: ``home/`` (свой ``COD_DOC_HOME`` с ``config.yaml`` и
  ``adapters.json``), ``repo/.cod-doc/state.db`` (схема на голове, проект
  ``assist-demo`` с образцовыми данными), ``scenario.json``; печатает команду
  запуска сервера. Повторный вызов пересоздаёт каталог;
* ``scenario`` — сменить сценарий модели без пересоздания БД;
* ``serve`` — ``cod-doc serve`` стенда.

Изоляция — как у ``tests/conftest.py``: все ``COD_DOC_*`` окружения
вычищаются (иначе ``COD_DOC_DB_URL`` или ``COD_DOC_LLM_ADAPTER`` пользователя
направили бы стенд в настоящую БД или к настоящей модели), ``cwd`` сервера —
каталог стенда вне любого проекта (workspace discovery ищет ``.cod-doc/state.db``
вверх от ``cwd``), ``agent_enabled: false`` — демон и рутины не запускаются.

Адаптер — плагин ``tests._scripted_adapter.ScriptedAdapter`` через
``adapters.json``; ``PYTHONPATH`` указывает на корень репозитория. Стенд — инструмент
проверки, в пакет не входит.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = Path(__file__).resolve().parent / "assist_stand" / "scenarios"
SLUG = "assist-demo"
AUTHOR = "human:stand"
MARKER = "stand.json"
DEFAULT_DIR = Path("/tmp/assist-stand")
DEFAULT_PORT = 8791
ADAPTERS = [{"name": "scripted", "module": "tests._scripted_adapter", "class": "ScriptedAdapter"}]


class StandError(Exception):
    pass


def stand_env(stand: Path) -> dict[str, str]:
    """Окружение процесса стенда: без ``COD_DOC_*`` пользователя, со своим домом."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("COD_DOC_")}
    path = env.get("PYTHONPATH")
    env |= {
        "COD_DOC_HOME": str(stand / "home"),
        "COD_DOC_ASSIST_SCRIPT": str(stand / "scenario.json"),
        "COD_DOC_KEYCHAIN": "0",
        "PYTHONPATH": os.pathsep.join([str(REPO_ROOT), *([path] if path else [])]),
    }
    return env


def _check_location(stand: Path) -> None:
    """Каталог вне репозитория и вне любого проекта: иначе сервер увидит его БД."""
    if stand.is_relative_to(REPO_ROOT):
        raise StandError(f"{stand}: каталог стенда внутри репозитория {REPO_ROOT}")
    for parent in stand.parents:
        if (parent / ".cod-doc" / "state.db").exists():
            raise StandError(f"{stand}: выше лежит проект {parent} — его найдёт discovery")


def _scenario(name: str) -> Path:
    path = SCENARIOS / f"{name}.json"
    if not path.is_file():
        known = ", ".join(sorted(p.stem for p in SCENARIOS.glob("*.json")))
        raise StandError(f"нет сценария {name!r}; есть: {known}")
    return path


def _require_stand(stand: Path) -> None:
    if not (stand / MARKER).is_file():
        raise StandError(f"{stand}: не стенд (нет {MARKER}); сначала init")


def _recreate(stand: Path) -> None:
    """Пересоздать каталог; чужой непустой каталог не удаляется."""
    _check_location(stand)
    if stand.exists():
        if any(stand.iterdir()) and not (stand / MARKER).is_file():
            raise StandError(f"{stand}: непустой каталог без {MARKER} — не стенд, не удаляю")
        shutil.rmtree(stand)
    (stand / "home").mkdir(parents=True)
    (stand / "repo").mkdir()
    # маркер сразу: каталог, где init упал посередине, повторный init тоже удалит
    (stand / MARKER).write_text(json.dumps({"slug": SLUG}) + "\n")


def _seed(stand: Path) -> None:
    """Конфиг, схема и образцовые данные — через сервисы, в изолированном окружении."""
    os.environ.clear()
    os.environ.update(stand_env(stand))
    os.chdir(stand)
    sys.path.insert(0, str(REPO_ROOT))

    from cod_doc.config import Config, ProjectEntry
    from cod_doc.domain.entities import DocumentStatus, DocumentType, Priority, TaskType
    from cod_doc.infra.db import db_for_entry, transactional
    from cod_doc.services import (
        adr_service,
        comment_service,
        doc_service,
        event_wiring,
        finding_service,
        persona_service,
        plan_service,
        project_service,
        question_service,
        story_service,
        task_service,
    )
    from cod_doc.services.project_lookup import find_project_id

    event_wiring.install()
    cfg = Config(
        api_key="sk-stand",
        model="stand/main",
        lite_model="stand/lite",
        llm_adapter="scripted",
        agent_enabled=False,
    )
    entry = ProjectEntry(name=SLUG, path=str(stand / "repo"))
    cfg.add_project(entry)
    project_service.init_project(entry)

    factory, engine = db_for_entry(entry)
    try:
        with transactional(factory) as s:
            pid = find_project_id(s, SLUG)
            assert pid is not None
            question_service.create(
                s, project_id=pid, question_id="Q-001", author=AUTHOR,
                title="Какой формат экспорта выбрать?",
                question="Экспорт отчётов нужен к концу квартала. В каком формате его отдавать?",
                options=[("CSV", "Просто, открывается в любой таблице")],
            )  # fmt: skip
            doc = doc_service.create(
                s, project_id=pid, doc_key="guide", type=DocumentType.GUIDE,
                status=DocumentStatus.DRAFT, title="Руководство по экспорту", author=AUTHOR, owner="stand",
            )  # fmt: skip
            assert doc.row_id is not None
            # ASI-080: черновик с пустой секцией и числом без ссылки — замечания check
            sections = [
                ("formats", "Форматы", "Поддерживается CSV. JSON — в планах."),
                ("limits", "Ограничения",
                 "Не больше 10 000 строк за один экспорт.\n\nВремя ответа — 200 мс."),
                ("examples", "Примеры", ""),
            ]  # fmt: skip
            for position, (anchor, heading, body) in enumerate(sections):
                doc_service.add_section(
                    s, project_id=pid, document_id=doc.row_id, anchor=anchor, heading=heading,
                    level=2, position=position, body=body, author=AUTHOR,
                )  # fmt: skip
            # ASI-063: два открытых комментария к первой секции — «Применить комментарии»
            for body in ("Почему JSON только в планах? Он уже нужен интеграциям.",
                         "Напишите, кому какой формат подходит."):  # fmt: skip
                comment_service.create(
                    s, project_id=pid, document_id=doc.row_id, body=body, author=AUTHOR,
                    anchor="formats",
                )  # fmt: skip
            # ASI-062: документ без секций — кнопка «Развернуть документ», сценарий expand
            doc_service.create(
                s, project_id=pid, doc_key="empty-doc", type=DocumentType.GUIDE,
                status=DocumentStatus.DRAFT, title="Экспорт: инструкция", author=AUTHOR,
                owner="stand", preamble="Как выгрузить отчёт и что в нём будет.",
            )  # fmt: skip
            plan = plan_service.create_plan(
                s, project_id=pid, scope="stand", principle=None, author=AUTHOR
            )
            section = plan_service.create_section(
                s, project_id=pid, plan_scope="stand", letter="A", title="Экспорт", author=AUTHOR
            )
            assert plan.row_id is not None and section.row_id is not None
            task_service.create(
                s, project_id=pid, plan_id=plan.row_id, section_id=section.row_id,
                title="Экспорт отчётов в CSV", type=TaskType.FEATURE, priority=Priority.MEDIUM,
                author=AUTHOR,
            )  # fmt: skip
            # ASI-071: история с одним критерием («Задачи по истории») и ADR в proposed
            persona_service.create(
                s, project_id=pid, key="analyst", title="аналитик", kind="human", author=AUTHOR
            )
            story_service.create(
                s, project_id=pid, story_id="US-001", acted_by=["analyst"],
                narrative="Хочу выгружать отчёт в CSV, чтобы считать его в таблице",
                priority=Priority.MEDIUM, author=AUTHOR,
                acceptance=["Выгруженный файл открывается в табличном редакторе"],
            )  # fmt: skip
            adr_service.create(
                s, project_id=pid, adr_id="ADR-001", title="Формат экспорта отчётов",
                status="proposed", context="Интеграциям и людям нужен один формат.",
                decision="Экспортируем CSV.", author=AUTHOR,
            )  # fmt: skip
            # ASI-073: битая ссылка и открытая находка — строки очереди куратора
            faq = doc_service.create(
                s, project_id=pid, doc_key="faq", type=DocumentType.GUIDE,
                status=DocumentStatus.DRAFT, title="Экспорт: вопросы", author=AUTHOR, owner="stand",
            )  # fmt: skip
            assert faq.row_id is not None
            doc_service.add_section(
                s, project_id=pid, document_id=faq.row_id, anchor="links", heading="Ссылки",
                level=2, position=0, body="Подробнее — в [старом руководстве](old-guide.md).",
                author=AUTHOR,
            )  # fmt: skip
            finding_service.ingest_findings(
                s, project_id=pid, source_run_id="stand-seed",
                seeds=[finding_service.FindingSeed(
                    fingerprint="stand-empty-examples", source="routine", source_ref="stand",
                    title="Секция «Примеры» руководства пустая", severity="minor", path="guide.md",
                )],
            )  # fmt: skip
    finally:
        engine.dispose()


def init(stand: Path, scenario: str, port: int) -> None:
    source = _scenario(scenario)
    _recreate(stand)
    (stand / "home" / "adapters.json").write_text(json.dumps(ADAPTERS, indent=2) + "\n")
    shutil.copyfile(source, stand / "scenario.json")
    _seed(stand)
    print(f"Стенд готов: {stand} (проект {SLUG}, сценарий {scenario})")
    print("Запуск сервера:")
    print(f"  {sys.executable} {Path(__file__).resolve()} serve --dir {stand} --port {port}")
    print(f"Страница: http://localhost:{port}/p/{SLUG}/questions/Q-001")


def set_scenario(stand: Path, name: str) -> None:
    _require_stand(stand)
    shutil.copyfile(_scenario(name), stand / "scenario.json")
    print(f"Сценарий {name}: действует с ближайшего хода, без рестарта сервера")


def serve(stand: Path, port: int) -> None:
    _require_stand(stand)
    _check_location(stand)
    os.chdir(stand)
    argv = [sys.executable, "-c", "from cod_doc.cli import main; main()"]
    os.execve(sys.executable, [*argv, "serve", "--port", str(port)], stand_env(stand))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    sub = parser.add_subparsers(dest="command", required=True)
    p_init = sub.add_parser("init", help="создать или пересоздать стенд")
    p_init.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    p_init.add_argument("--scenario", default="answer")
    p_init.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_scn = sub.add_parser("scenario", help="сменить сценарий модели")
    p_scn.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    p_scn.add_argument("name")
    p_srv = sub.add_parser("serve", help="запустить cod-doc serve стенда")
    p_srv.add_argument("--dir", type=Path, default=DEFAULT_DIR)
    p_srv.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args(argv)
    stand = args.dir.expanduser().resolve()
    try:
        if args.command == "init":
            init(stand, args.scenario, args.port)
        elif args.command == "scenario":
            set_scenario(stand, args.name)
        else:
            serve(stand, args.port)
    except StandError as exc:
        print(f"assist_stand: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
