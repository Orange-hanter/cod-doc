"""Вернуть критерии приёмки и связи историй из бэкапа ``state.db`` (DEBT-012).

Первая версия миграции 0034 пересоздавала ``user_story`` и теряла по CASCADE
``story_acceptance`` и ``story_link``. Скрипт сравнивает бэкап с живой базой:

    python3 scripts/restore_story_rows.py --emit <бэкап.db>:<слаг>... \\
        | ssh <узел> 'cd /root/cod-doc && docker compose exec -T cod-doc python -I -'

``--emit`` печатает этот же файл с данными бэкапа внутри; на узле он исполняется
кодом установленного cod-doc. Без ``--apply`` (после ``-``) только печатает план.

Правила: у истории без критериев они добавляются все; если критерии уже есть и
отличаются — история не трогается и попадает в список. Недостающие связи
добавляются; связь на удалённую задачу или документ пропускается и печатается.
Историй скрипт не создаёт. Запись идёт через ``story_service`` (ревизии и события),
одной транзакцией на проект; после неё проект перечитывается и сверяется с планом,
расхождение откатывает транзакцию. Перед записью база копируется рядом с собой:
``state.db.before-restore-<время>``.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "claude-restore"
REASON = "DEBT-012: восстановление из бэкапа до миграции 0034"

_PAYLOAD: str | None = None


class StoryRows(TypedDict):
    story_id: str
    narrative: str
    criteria: list[str]
    links: list[list[str]]


class Plan(TypedDict):
    criteria: list[tuple[str, str]]
    links: list[tuple[str, str, str, str]]
    skipped: list[str]
    notes: list[str]


def read_backup(path: Path, slug: str) -> list[StoryRows]:
    """Истории проекта ``slug`` из бэкапа; база открывается только на чтение."""
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        stories = db.execute(
            "SELECT s.row_id, s.story_id, s.narrative FROM user_story s"
            " JOIN project p ON p.row_id = s.project_id WHERE p.slug = ? ORDER BY s.story_id",
            (slug,),
        ).fetchall()
        if not stories:
            raise SystemExit(f"{path}: нет историй проекта {slug!r}")
        rows: list[StoryRows] = []
        for row_id, story_id, narrative in stories:
            criteria = db.execute(
                "SELECT position, criterion, met FROM story_acceptance"
                " WHERE story_id = ? ORDER BY position",
                (row_id,),
            ).fetchall()
            if any(met for _pos, _text, met in criteria):
                raise SystemExit(f"{slug} {story_id}: в бэкапе есть met=1, скрипт его не переносит")
            if [pos for pos, _text, _met in criteria] != list(range(len(criteria))):
                raise SystemExit(f"{slug} {story_id}: номера критериев с пропусками")
            links = db.execute(
                "SELECT to_kind, to_ref, relation FROM story_link WHERE story_id = ? ORDER BY row_id",
                (row_id,),
            ).fetchall()
            rows.append(
                StoryRows(
                    story_id=story_id,
                    narrative=narrative,
                    criteria=[text for _pos, text, _met in criteria],
                    links=[list(link) for link in links],
                )
            )
        return rows
    finally:
        db.close()


def make_plan(session: Session, project_id: ProjectId, backup: list[StoryRows]) -> Plan:
    from sqlalchemy import select

    from cod_doc.infra.models import (
        DocumentModel,
        ModuleModel,
        StoryAcceptanceModel,
        StoryLinkModel,
        TaskModel,
        UserStoryModel,
    )

    targets = {
        "task": set(
            session.scalars(select(TaskModel.task_id).where(TaskModel.project_id == project_id))
        ),
        "document": set(
            session.scalars(
                select(DocumentModel.doc_key).where(DocumentModel.project_id == project_id)
            )
        ),
        "module": set(
            session.scalars(
                select(ModuleModel.module_id).where(ModuleModel.project_id == project_id)
            )
        ),
    }
    plan = Plan(criteria=[], links=[], skipped=[], notes=[])
    for old in backup:
        story_id = old["story_id"]
        story = session.scalars(
            select(UserStoryModel).where(
                UserStoryModel.project_id == project_id, UserStoryModel.story_id == story_id
            )
        ).one_or_none()
        if story is None:
            plan["skipped"].append(f"{story_id}: истории больше нет")
            continue
        if story.narrative != old["narrative"]:
            plan["notes"].append(f"{story_id}: текст истории с тех пор изменён")
        live = list(
            session.scalars(
                select(StoryAcceptanceModel.criterion)
                .where(StoryAcceptanceModel.story_id == story.row_id)
                .order_by(StoryAcceptanceModel.position)
            )
        )
        if not live:
            plan["criteria"] += [(story_id, text) for text in old["criteria"]]
        elif live != old["criteria"]:
            plan["skipped"].append(
                f"{story_id}: критерии уже есть и отличаются ({len(live)} против "
                f"{len(old['criteria'])} в бэкапе)"
            )
        edges = {
            (str(link.to_kind), link.to_ref, str(link.relation))
            for link in session.scalars(
                select(StoryLinkModel).where(StoryLinkModel.story_id == story.row_id)
            )
        }
        for kind, ref, relation in old["links"]:
            if (kind, ref, relation) in edges:
                continue
            if ref not in targets.get(kind, set()):
                plan["skipped"].append(f"{story_id} → {kind} {ref}: цели больше нет")
                continue
            plan["links"].append((story_id, kind, ref, relation))
    return plan


def apply_plan(session: Session, project_id: ProjectId, plan: Plan) -> None:
    from cod_doc.domain.entities import StoryLinkKind, StoryRelation
    from cod_doc.services import story_service

    for story_id, text in plan["criteria"]:
        story_service.add_criterion(
            session,
            project_id=project_id,
            story_id=story_id,
            criterion=text,
            author=AUTHOR,
            reason=REASON,
        )
    for story_id, kind, ref, relation in plan["links"]:
        story_service.link(
            session,
            project_id=project_id,
            story_id=story_id,
            to_kind=StoryLinkKind(kind),
            to_ref=ref,
            relation=StoryRelation(relation),
            author=AUTHOR,
            reason=REASON,
        )
    session.flush()


def copy_database(url: str) -> Path:
    """Копия SQLite-базы через backup API: рядом может писать живой сервер."""
    source = Path(url.removeprefix("sqlite:///"))
    if not url.startswith("sqlite:///") or not source.is_file():
        raise SystemExit(f"копирую только файл SQLite, а база проекта — {url.split(':')[0]}")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = source.with_name(f"{source.name}.before-restore-{stamp}")
    src, dst = sqlite3.connect(source), sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return target


def run(payload: dict[str, list[StoryRows]], *, apply: bool) -> None:
    from cod_doc.config import Config
    from cod_doc.infra.db import db_for_entry, transactional
    from cod_doc.services import event_wiring
    from cod_doc.services.project_lookup import require_project_id

    event_wiring.install()
    config = Config.load()
    for slug, backup in payload.items():
        entry = config.get_project(slug)
        if entry is None:
            raise SystemExit(f"проекта {slug!r} нет в реестре узла")
        factory, engine = db_for_entry(entry)
        try:
            if apply:
                print(f"\nкопия базы: {copy_database(engine.url.render_as_string())}")
            with transactional(factory) as session:
                project_id = require_project_id(session, slug)
                plan = make_plan(session, project_id, backup)
                total_criteria = sum(len(story["criteria"]) for story in backup)
                total_links = sum(len(story["links"]) for story in backup)
                print(
                    f"\n{slug}: в бэкапе историй {len(backup)}, критериев {total_criteria}, "
                    f"связей {total_links}"
                )
                print(f"  добавить: критериев {len(plan['criteria'])}, связей {len(plan['links'])}")
                for line in plan["notes"]:
                    print(f"  заметка: {line}")
                for line in plan["skipped"]:
                    print(f"  пропущено: {line}")
                if not apply:
                    continue
                apply_plan(session, project_id, plan)
                rest = make_plan(session, project_id, backup)
                if rest["criteria"] or rest["links"] or rest["skipped"] != plan["skipped"]:
                    raise RuntimeError(f"{slug}: после записи есть расхождение с бэкапом, откат")
            print("  записано и сверено с бэкапом")
        finally:
            engine.dispose()
    if not apply:
        print("\nЭто план, в базу ничего не записано. Запись — с --apply.")


def main(argv: list[str]) -> int:
    if _PAYLOAD is not None:
        run(json.loads(_PAYLOAD), apply="--apply" in argv)
        return 0
    if len(argv) < 2 or argv[0] != "--emit":  # noqa: PLR2004 — --emit и хотя бы один бэкап
        print(__doc__)
        return 2
    payload: dict[str, list[StoryRows]] = {}
    for spec in argv[1:]:
        path, _, slug = spec.rpartition(":")
        payload[slug] = read_backup(Path(path), slug)
    source = Path(__file__).read_text(encoding="utf-8")
    marker = "_PAYLOAD: str | None = None\n"
    data = json.dumps(json.dumps(payload))
    print(source.replace(marker, f"_PAYLOAD: str | None = {data}\n", 1))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
