"""RFC 25 §3.5 (CUR-016): «doc card» куратора — один вызов вместо четырёх.

Аналог task card (:func:`cod_doc.services.agent_service._build_task_card`),
но для санитарии документации. Куратор на профиле ``agent`` до сих пор был
обязан сам сшивать четыре источника — ``ctx_drift``, ссылки гейта, реестр
хэшей ``MASTER.md`` и открытые findings — и сам решать, за что браться
первым. ``next()`` собирает их в одну карточку и отдаёт очередь с уже
проставленным приоритетом и готовой командой на каждый пункт.

Модуль **read-only**: ни одной мутации, поэтому вызывающий держит
``transactional(sf, commit=False)``. Activity event не эмитится осознанно —
эмитить нечего (см. ``tests/services/test_activity_write_path.py``: гейт
смотрит write-сервисы, а не сборщики контекста).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.core.hash_calc import HashFinding
    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.curator_payloads import (
        CuratorMeta,
        CuratorQueue,
        DocCard,
        DriftCard,
        LinkRow,
        PriorityItem,
        QuestionsCard,
        SkillRef,
        StaleQuestion,
        UnplacedCard,
    )
    from cod_doc.services.finding_service import FindingPayload

#: Потолок скиллов в карточке — тот же бюджет контекста, что у task card.
_SKILL_CAP = 4

#: Скиллы куратора: база (``orchestrator``) плюс три профильных. Порядок
#: значим — ``orchestrator`` всегда первый. В task card его нет: там база —
#: ``task-standard``, а тело ``orchestrator`` запрещает ``agent_pick``.
_CURATOR_SKILLS: tuple[str, ...] = (
    "orchestrator",
    "drift-handling",
    "ground-truth-reconcile",
    "doc-style",
)

#: Сколько открытых findings тянуть в карточку. Очередь всё равно режется
#: ``limit``, но карточка остаётся обозримой даже при большом хвосте.
_FINDINGS_CAP = 50

#: Потолки раздела вопросов в карточке и порог «застоявшегося» вопроса.
_QUESTION_LINKS_CAP = 20
_STALE_QUESTIONS_CAP = 10
_QUESTION_STALE_DAYS = 30

#: Сколько ключей advisory-документов перечислять в карточке. Остальные
#: отражены только в ``advisory.count``: список нужен как образец, а не как
#: реестр — полный даёт ``ctx_drift``.
_ADVISORY_KEYS_CAP = 10

# --------------------------------------------------------------------- #
# Порядок очереди. Числа — ранги сортировки, не «важность в процентах».  #
# Шкала одна на все виды находок, поэтому и живёт одной таблицей:        #
# missing > conflict > edited_in_place > LINK-BROKEN > sync_conflict >  #
# hash BROKEN > hash STALE > stale_export > unplaced > finding.         #
# --------------------------------------------------------------------- #
_RANK_DRIFT_MISSING = 0
# ACU-001: правки с обеих сторон. Выше edited_in_place: там import чинит
# без потерь, здесь любой автоматический шаг теряет одну из правок.
_RANK_DRIFT_CONFLICT = 1
_RANK_DRIFT_EDITED = 2
_RANK_LINK_BROKEN = 3
# CLO-026 (RFC 29 §3.7): открытые конфликты синхронизации — ниже битых
# ссылок, выше Инбокса. В БД лежит «наше», «их» ждёт в конфликте: данные не
# потеряны, но реплики расходятся, пока человек не выберет. Выше реестра
# хэшей: тот лечится пересчётом без решения человека.
_RANK_SYNC_CONFLICT = 4
_RANK_MASTER_BROKEN = 5
_RANK_MASTER_STALE = 6
_RANK_DRIFT_STALE_EXPORT = 7
# ADO-116: неразложенные документы. Ниже всего, что рвёт целостность, — они
# находимы поиском и не теряются, — но выше внешних находок: пока корпус не
# разложен, навигация по нему не работает, а RFC 25 §3.1 прямо относит
# «неклассифицированный import» к работе куратора.
_RANK_UNPLACED = 8
_RANK_FINDING = 9
# OQM-005: битая ссылка открытого вопроса рвёт навигацию так же, как битая
# ссылка в документе, — тот же ранг. Застоявшийся вопрос — не поломка, а
# напоминание: ниже всех внешних находок.
_RANK_QUESTION_LINK_BROKEN = _RANK_LINK_BROKEN
# OQM-010: задачи под вопрос закрыты, а вопрос открыт — почти наверняка
# забытый ответ. Важнее «давно не трогали»: здесь есть что сделать прямо сейчас.
_RANK_QUESTION_ANSWERED = 10
# ACU-007 (RFC 28 §3.5): предложения, которые куратор оставил человеку
# (approval и открытые вопросы автора `agent:curator`). Тот же ярус, что и
# находки: ход за человеком, но целостность корпуса не страдает.
_RANK_PROPOSALS = _RANK_FINDING

#: Автор, под которым фоновый куратор пишет предложения (RFC 28 §3.10 п.7).
CURATOR_AUTHOR = "agent:curator"
_RANK_QUESTION_STALE = 11

_DRIFT_RANK: dict[str, int] = {
    "missing": _RANK_DRIFT_MISSING,
    "conflict": _RANK_DRIFT_CONFLICT,
    "edited_in_place": _RANK_DRIFT_EDITED,
    "stale_export": _RANK_DRIFT_STALE_EXPORT,
}

_MASTER_RANK: dict[str, int] = {
    "BROKEN": _RANK_MASTER_BROKEN,
    "STALE": _RANK_MASTER_STALE,
}

#: Подставляется в команды, когда слаг проекта вызывающим не передан.
_SLUG_PLACEHOLDER = "<project>"

#: Имя самого дорогого раздела карточки: его сбор обходит каждую секцию
#: корпуса, и только он умеет не собираться (``skip_links``).
_SECTION_LINKS = "links"

_NEXT_ACTIONS: tuple[str, ...] = (
    "Правила скиллов — curator_next(project=..., include_skill_bodies=true); прочти до работы.",
    "Бери priority[0]: в нём уже лежит готовая команда (suggested_action).",
    "Правку файла фиксируй в БД: `cod-doc doc import <path> -p <slug>`, не наоборот.",
    "После правки тела документа обнови реестр: `cod-doc hash update MASTER.md`.",
    "Повторный curator_next(project=...) безопасен: карточка read-only.",
    "Нужна политика человека — agent_report(kind='approval_request', ...).",
)

_SUCCESS_CRITERIA: tuple[str, ...] = (
    "ctx_drift(project) не показывает missing / conflict / edited_in_place / stale_export.",
    "Ни одной нерезолвящейся ссылки (LINK-BROKEN) в затронутых документах.",
    "Реестр хэшей MASTER.md без BROKEN / STALE.",
    "Открытые findings либо промоутнуты в задачу, либо сняты с обоснованием.",
    "Инбокс дерева документации пуст: каждый документ лежит в разделе.",
)


def _curator_skills(*, include_bodies: bool) -> list[SkillRef]:
    """Скиллы куратора: имя и описание, тела — только по запросу.

    Тела четырёх скиллов были основной массой ответа ``curator_next``
    (RFC 27 F1), а нужны они один раз за сессию, не на каждый вызов.
    Поэтому по умолчанию — ``{name, description}``; ``include_bodies=True``
    добавляет ``body``: на профиле ``agent`` нет ``skill_get``, и другого
    пути к правилам drift-handling у куратора нет.
    Неизвестное имя молча пропускается — каталог скиллов поставляется
    пакетом и может отстать от этого списка.
    """
    from cod_doc.services.skill_service import get_skill_body, list_skills, one_liner

    by_name = {s["name"]: s for s in list_skills()}
    out: list[SkillRef] = []
    for name in _CURATOR_SKILLS[:_SKILL_CAP]:
        record = by_name.get(name)
        if record is None:
            continue
        # Описание — строкой меню, как в agent_capabilities: полное с
        # триггерами стоило ~0.5 КБ на скилл, а правила всё равно в теле.
        skill: SkillRef = {
            "name": name,
            "description": one_liner(record.get("description")),
        }
        if include_bodies:
            skill["body"] = get_skill_body(name) or ""
        out.append(skill)
    return out


def _drift_card(
    session: Session,
    project_id: ProjectId,
    root_path: Path,
) -> DriftCard:
    """Дрейф проекта в форме MCP-тула ``ctx_drift`` (минус ``project``, плюс ``advisory``).

    Слаг сюда не приезжает — сервис знает только ``project_id``; поверхности
    (``curator_next`` / ``cod-doc ctx next``) дописывают его сами.

    ``issues`` — только документы, чьё содержимое разошлось (не ``in_sync``).
    ``in_sync``-строки попадают в ``issues`` проекции лишь из-за расхождения
    frontmatter (ADO-092) или осиротевших секций (ADO-213); в очередь
    действий их не пускает ``_drift_priority``, а в карточке они раздували
    ответ до ≈25 КБ (RFC 27 F1). Поэтому они сведены в ``advisory``: число и
    первые ``_ADVISORY_KEYS_CAP`` ключей — полный список отдаёт ``ctx_drift``.
    ``counts`` — счётчики проекции без изменений (``metadata_mismatch`` и
    ``orphan_sections`` в них остаются). Хэши в строках короткие.
    """
    from cod_doc.services import projection_service

    report = projection_service.detect_project_drift(session, project_id, root_path=root_path)
    in_sync = projection_service.DriftStatus.IN_SYNC
    issues = [
        item.as_payload(hashes="short")
        for item in report.issues
        if item.report.status is not in_sync
    ]
    advisory_keys = [item.doc_key for item in report.issues if item.report.status is in_sync]
    return {
        "total_docs": report.total_docs,
        "problem_count": len(issues),
        "counts": report.counts,
        "issues": issues,
        "advisory": {
            "count": len(advisory_keys),
            "doc_keys": advisory_keys[:_ADVISORY_KEYS_CAP],
        },
    }


def _link_card(session: Session, project_id: ProjectId) -> list[LinkRow]:
    """Нерезолвящиеся ссылки/якоря — тот же сборщик, что у drift-гейта PR."""
    from cod_doc.services import doc_service, drift_gate_service

    docs = doc_service.list_for_project(session, project_id)
    return [
        {
            "path": f.path,
            "doc_key": f.doc_key,
            "anchor": f.anchor,
            "code": f.code,
            "severity": f.severity,
            "title": f.title,
            "body": f.body,
        }
        for f in drift_gate_service.link_findings(session, docs)
    ]


def _master_card(
    session: Session, project_id: ProjectId, master_path: Path, root_path: Path
) -> list[HashFinding]:
    """Реестр гибридных ссылок MASTER.md: находки ``BROKEN`` / ``STALE``.

    DEBT-009: реестр читается из БД, если ``MASTER.md`` — документ проекта:
    пересчёт пишет туда, и отстающий файл держал бы находки открытыми вечно.
    """
    from cod_doc.services import hash_service

    return hash_service.stale_refs(session, project_id, master_path, root_path)


def _unplaced_card(session: Session, project_id: ProjectId) -> UnplacedCard:
    """Сколько документов не разложено по разделам дерева (ADO-116).

    Ключи не перечисляем: их бывает сотня после хаотичного импорта, а
    действие на всех одно — прогнать раскладку. Список смотрят
    ``doc_tree_unplaced`` и Инбокс на экране документации.
    """
    from cod_doc.services import doc_tree_service

    return {
        "count": doc_tree_service.unplaced_count(session, project_id),
        "tree_seeded": bool(doc_tree_service.list_nodes(session, project_id)),
    }


def _findings_card(session: Session, project_id: ProjectId) -> list[FindingPayload]:
    """Открытые внешние находки (RFC 22): ai_review / zairgrush / routines."""
    from cod_doc.services.finding_service import list_findings

    return list_findings(session, project_id, status="open", limit=_FINDINGS_CAP)


def _questions_card(session: Session, project_id: ProjectId) -> QuestionsCard:
    """Открытые вопросы, требующие внимания: битые ссылки и застоявшиеся.

    Битость — по последнему ``question verify``: карточка только читает и сама
    ссылки не перепроверяет.
    """
    from cod_doc.domain.entities import QuestionStatus
    from cod_doc.services import question_service

    broken = question_service.broken_links(session, project_id=project_id)
    cutoff = datetime.now(UTC) - timedelta(days=_QUESTION_STALE_DAYS)
    stale: list[StaleQuestion] = [
        {"question_id": q.question_id, "title": q.title, "priority": str(q.priority)}
        for q in question_service.list_for_project(session, project_id, status=QuestionStatus.OPEN)
        if q.last_updated is not None and _as_utc(q.last_updated) < cutoff
    ]
    return {
        "broken_links": [
            {
                "question_id": b.question_id,
                "to_kind": b.to_kind,
                "to_ref": b.to_ref,
                "broken_reason": b.broken_reason,
            }
            for b in broken[:_QUESTION_LINKS_CAP]
        ],
        "stale": stale[:_STALE_QUESTIONS_CAP],
        "answered": question_service.answered_by_tasks(session, project_id)[:_STALE_QUESTIONS_CAP],
    }


def _as_utc(value: datetime) -> datetime:
    """SQLite отдаёт время без таймзоны; в БД оно всегда UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _question_priorities(card: QuestionsCard, slug: str) -> list[tuple[int, PriorityItem]]:
    """Пункты очереди по вопросам: по одному на битую ссылку и на застоявшийся вопрос."""
    items: list[tuple[int, PriorityItem]] = []
    for b in card["broken_links"]:
        qid = b["question_id"]
        items.append(
            (
                _RANK_QUESTION_LINK_BROKEN,
                {
                    "kind": "question_link",
                    "ref": f"{qid} → {b['to_kind']}:{b['to_ref']}",
                    "reason": str(b["broken_reason"] or "ссылка вопроса не резолвится"),
                    "suggested_action": f"cod-doc question show {qid} -p {slug}",
                },
            )
        )
    for q in card["answered"]:
        qid = q["question_id"]
        tasks = ", ".join(q["tasks"])
        items.append(
            (
                _RANK_QUESTION_ANSWERED,
                {
                    "kind": "question_answered",
                    "ref": qid,
                    "reason": f"все задачи под вопрос сделаны ({tasks}) — {q['title']}",
                    "suggested_action": (
                        f'cod-doc question resolve {qid} -p {slug} -r "ответ из {tasks}"'
                    ),
                },
            )
        )
    for old in card["stale"]:
        qid = old["question_id"]
        items.append(
            (
                _RANK_QUESTION_STALE,
                {
                    "kind": "question",
                    "ref": qid,
                    "reason": (
                        f"{old['priority']}: открыт больше {_QUESTION_STALE_DAYS} дней "
                        f"без правок — {old['title']}"
                    ),
                    "suggested_action": f"cod-doc question show {qid} -p {slug}",
                },
            )
        )
    return items


def _drift_priority(issue: Mapping[str, object], slug: str) -> tuple[int, PriorityItem] | None:
    """Пункт очереди по одной drift-находке, или ``None`` для ``in_sync``.

    ``in_sync`` попадает в ``issues`` только из-за расхождения frontmatter
    (ADO-092) — это advisory, в очередь действий его не ставим.
    """
    status = str(issue["status"])
    rank = _DRIFT_RANK.get(status)
    if rank is None:
        return None
    doc_key = str(issue["doc_key"])
    path = str(issue["path"])
    if status == "edited_in_place":
        reason = f"файл {path} правился на диске — правка не доехала до БД"
        action = f"cod-doc doc import {path} -p {slug}"
    elif status == "conflict":
        reason = (
            f"после выгрузки правили и БД, и файл {path} — ни import, ни export "
            "не сведут их без потери; решает человек"
        )
        action = f"cod-doc doc export {doc_key} -p {slug} --dry-run"
    elif status == "missing":
        reason = f"документ есть в БД, файла {path} нет на диске"
        action = f"cod-doc doc export {doc_key} -p {slug}"
    else:  # stale_export
        reason = f"в БД есть изменения, которых нет в файле {path}"
        action = f"cod-doc doc export {doc_key} -p {slug}"
    return rank, {
        "kind": "drift",
        "ref": doc_key,
        "reason": reason,
        "suggested_action": action,
    }


def _link_priority(link: LinkRow, slug: str) -> tuple[int, PriorityItem]:
    """Пункт очереди по одной нерезолвящейся ссылке."""
    doc_key = str(link["doc_key"])
    anchor = link.get("anchor")
    ref = f"{doc_key}#{anchor}" if anchor else doc_key
    return _RANK_LINK_BROKEN, {
        "kind": "link",
        "ref": ref,
        "reason": str(link.get("title", "")),
        "suggested_action": (
            f'link_verify(project="{slug}", doc_key="{doc_key}", anchor="{anchor}")'
        ),
    }


def _master_priority(
    finding: HashFinding,
    master_rel: str,
) -> tuple[int, PriorityItem] | None:
    """Пункт очереди по одной записи реестра хэшей MASTER.md.

    ``STALE`` лечится пересчётом реестра. ``BROKEN`` — нет: пересчёт только
    предупредит, файл всё равно отсутствует, поэтому скилл ``drift-handling``
    велит заводить задачу восстановления, а первый шаг к ней — найти, где
    файл потерялся.
    """
    status = finding["status"]
    rank = _MASTER_RANK.get(status)
    if rank is None:
        return None
    path = finding["path"]
    if status == "STALE":
        reason = f"хэш {path} в реестре MASTER.md устарел (ожидался {finding['expected']})"
        action = f"cod-doc hash update {master_rel}"
    else:  # BROKEN
        reason = f"реестр MASTER.md ссылается на {path}, файла нет на диске"
        action = f"git log --diff-filter=D --oneline -- {path}"
    return rank, {
        "kind": "master",
        "ref": path,
        "reason": reason,
        "suggested_action": action,
    }


def _finding_priority(finding: FindingPayload, slug: str) -> tuple[int, PriorityItem]:
    """Пункт очереди по одной открытой внешней находке."""
    uid = str(finding["finding_uid"])
    return _RANK_FINDING, {
        "kind": "finding",
        "ref": uid,
        "reason": f"{finding.get('severity', 'unknown')}: {finding.get('title', '')}".strip(),
        "suggested_action": f'finding_get(project="{slug}", finding_uid="{uid}")',
    }


def _unplaced_priority(card: UnplacedCard, slug: str) -> tuple[int, PriorityItem] | None:
    """Один пункт на весь Инбокс: действие на всех неразложенных — одно.

    Пока дерево не засеяно, «не разложено» означает лишь «разделов нет» —
    тогда и предлагать надо сев, а не раскладку.
    """
    count = int(card["count"])
    if not count:
        return None
    if not card["tree_seeded"]:
        return _RANK_UNPLACED, {
            "kind": "unplaced",
            "ref": f"{count} docs",
            "reason": "дерево разделов не заведено — весь корпус вне навигации",
            "suggested_action": f'doc_tree_init(project="{slug}")',
        }
    return _RANK_UNPLACED, {
        "kind": "unplaced",
        "ref": f"{count} docs",
        "reason": f"{count} документов не разложено по разделам — Инбокс не разобран",
        "suggested_action": f'doc_tree_classify(project="{slug}", dry_run=true)',
    }


def _pending_proposals(session: Session, project_id: ProjectId) -> int:
    """Сколько решений ждёт человек от куратора: approval + открытые вопросы."""
    from sqlalchemy import func, select

    from cod_doc.infra.models import ApprovalModel
    from cod_doc.infra.models.questions import OpenQuestionModel

    approvals = session.execute(
        select(func.count()).where(
            ApprovalModel.project_id == project_id,
            ApprovalModel.status == "pending",
            ApprovalModel.requested_by == CURATOR_AUTHOR,
        )
    ).scalar_one()
    questions = session.execute(
        select(func.count()).where(
            OpenQuestionModel.project_id == project_id,
            OpenQuestionModel.status == "open",
            OpenQuestionModel.author == CURATOR_AUTHOR,
        )
    ).scalar_one()
    return int(approvals) + int(questions)


def _proposals_priority(count: int, slug: str) -> tuple[int, PriorityItem] | None:
    if not count:
        return None
    return _RANK_PROPOSALS, {
        "kind": "proposals",
        "ref": f"{count} pending",
        "reason": f"куратор ждёт решения по {count} предложениям (approval и вопросы)",
        "suggested_action": (
            f'approval_list(project="{slug}", status="pending"); cod-doc question list -p {slug}'
        ),
    }


def _sync_conflicts(session: Session, project_id: ProjectId) -> list[dict[str, object]]:
    """Открытые конфликты синхронизации проекта (RFC 29 §3.7, CLO-026)."""
    from cod_doc.services.sync_service import conflicts

    return conflicts.list_conflicts(session, project_id)


def _sync_conflicts_priority(
    open_conflicts: list[dict[str, object]], slug: str
) -> tuple[int, PriorityItem] | None:
    """Один пункт на все открытые конфликты: команда — разрешить самый старый.

    Пункт один, как у Инбокса: решение по каждому конфликту — человека, и
    очередь из десятка одинаковых строк вытеснила бы всё остальное.
    """
    if not open_conflicts:
        return None
    first = open_conflicts[0]
    count = len(open_conflicts)
    target = f"{first['entity_kind']} {first['entity_uid']}"
    if first["field"]:
        target += f".{first['field']}"
    return _RANK_SYNC_CONFLICT, {
        "kind": "sync_conflict",
        "ref": f"{count} open",
        "reason": (
            f"{count} конфликтов синхронизации ждут решения; первый — {first['kind']}: "
            f"{target}. В БД «наше», «их» лежит в конфликте"
        ),
        "suggested_action": (
            f"cod-doc sync conflicts -p {slug}; "
            f"cod-doc sync resolve {first['uid']} -p {slug} --take ours|theirs"
        ),
    }


def _build_priority(
    card: DocCard,
    *,
    slug: str,
    master_rel: str,
    pending_proposals: int = 0,
    sync_conflicts: list[dict[str, object]] | None = None,
) -> list[PriorityItem]:
    """Свести четыре источника в одну очередь и отсортировать по рангу.

    Сортировка стабильная: внутри одного ранга порядок остаётся тем, в
    котором находки пришли из своих источников (drift — порядок документов,
    ссылки — порядок секций, findings — newest-seen first).
    """
    drift_items = (_drift_priority(issue, slug) for issue in card["drift"]["issues"])
    master_items = (_master_priority(entry, master_rel) for entry in card["master"])
    ranked: list[tuple[int, PriorityItem]] = [item for item in drift_items if item is not None]
    ranked.extend(_link_priority(link, slug) for link in card["links"])
    ranked.extend(item for item in master_items if item is not None)
    ranked.extend(_finding_priority(f, slug) for f in card["findings"])
    ranked.extend(_question_priorities(card["questions"], slug))
    unplaced = _unplaced_priority(card["unplaced"], slug)
    if unplaced is not None:
        ranked.append(unplaced)
    proposals = _proposals_priority(pending_proposals, slug)
    if proposals is not None:
        ranked.append(proposals)
    conflicts = _sync_conflicts_priority(sync_conflicts or [], slug)
    if conflicts is not None:
        ranked.append(conflicts)
    ranked.sort(key=lambda pair: pair[0])
    return [item for _rank, item in ranked]


# Имя из контракта RFC 25 §3.5. Встроенный `next` в этом модуле не нужен, а
# зовут функцию всегда через модуль — `curator_service.next(...)`.
def next(
    session: Session,
    *,
    project_id: ProjectId,
    root_path: Path,
    master_path: Path,
    limit: int = 10,
    project_slug: str | None = None,
    skip_links: bool = False,
    include_skill_bodies: bool = False,
) -> CuratorQueue:
    """Собрать «doc card» куратора: что протухло и за что браться первым.

    Args:
        session: открытая сессия; вызывающий держит ``commit=False``.
        project_id: ``project.row_id`` — сервис не резолвит слаги.
        root_path: корень чекаута проекта (для сверки файлов на диске).
        master_path: путь к ``MASTER.md`` с реестром гибридных ссылок.
        limit: сколько пунктов очереди вернуть; остальное отражено в
            ``meta.truncated`` и ``meta.counts.priority_total``.
        project_slug: слаг для подстановки в ``suggested_action``. Без него
            в командах остаётся плейсхолдер ``<project>`` — карточка
            собирается, но копипастить её команды нельзя.
        skip_links: не собирать раздел ``links``. Сборка обходит КАЖДУЮ
            секцию корпуса и на каждой зовёт ``resolve_section`` — на
            больших проектах она доминирует по времени во всём вызове,
            а вызывающему, который ссылки чинить не собирается (``cod-doc
            update --skip-links``), этот обход не нужен вовсе. Умолчание
            ``False``: диагност общий, и ни ``curator_next``, ни drift-гейт
            PR своего поведения не меняют.
        include_skill_bodies: инлайнить тела скиллов в
            ``navigation.applicable_skills``. Тела четырёх скиллов — основная
            масса ответа (RFC 27 F1), поэтому умолчание ``False``: только
            ``{name, description}``. На профиле ``agent`` нет ``skill_get``,
            так что этот флаг — единственный путь куратора к телам.

    Returns:
        ``{"card": {drift, links, master, findings, unplaced, questions},
        "priority": [...], "navigation": {...}, "meta": {...}}``. Карточка —
        полный срез, ``priority`` — усечённая очередь действий по нему.

        ``card.drift.advisory`` — ``{count, doc_keys}`` по ``in_sync``-документам
        с расхождением frontmatter или осиротевшими секциями: в ``issues`` их
        нет. ``meta.counts`` считает их отдельно — ``drift_advisory`` рядом
        с ``drift_issues``.

        ``meta["not_collected"]`` перечисляет разделы карточки, которые не
        собирались, и появляется только когда такие есть. Пустой
        ``card["links"]`` при ``"links"`` в этом списке означает «не
        смотрели», а не «ссылки в порядке» — без такого признака следующий
        читатель принял бы одно за другое. Читать через
        ``meta.get("not_collected", [])``: у полной карточки ключа нет вовсе,
        и это намеренно — её форма не меняется.
    """
    slug = project_slug or _SLUG_PLACEHOLDER
    try:
        master_rel = str(master_path.relative_to(root_path))
    except ValueError:
        master_rel = str(master_path)

    card: DocCard = {
        "drift": _drift_card(session, project_id, root_path),
        "links": [] if skip_links else _link_card(session, project_id),
        "master": _master_card(session, project_id, master_path, root_path),
        "findings": _findings_card(session, project_id),
        "unplaced": _unplaced_card(session, project_id),
        "questions": _questions_card(session, project_id),
    }
    pending = _pending_proposals(session, project_id)
    open_conflicts = _sync_conflicts(session, project_id)
    priority = _build_priority(
        card,
        slug=slug,
        master_rel=master_rel,
        pending_proposals=pending,
        sync_conflicts=open_conflicts,
    )
    # Очередь собрана по полным находкам (reason берётся из title).
    # Поля находки-ссылки, которых нет в строке ``card.links``: ``title``
    # дословно уходит в ``priority[].reason``, ``path`` выводится из ``doc_key``,
    # ``severity`` у ``LINK-BROKEN`` всегда ``major`` (``drift_gate_service``),
    # ``anchor`` стоит в начале ``body`` и в ``priority[].ref``. Остаются
    # ``doc_key``/``code`` и ``body`` — единственное место, где сказано, ЧЕМ
    # ссылка битая. На живом cod-doc пять битых ссылок стоили 2.1 КБ карточки
    # (AFT-002); кириллический якорь — до 90 байт на строку.
    card["links"] = [
        {"doc_key": link["doc_key"], "code": link["code"], "body": link["body"]}
        for link in card["links"]
    ]

    meta: CuratorMeta = {
        "generated_at": datetime.now(UTC).isoformat(),
        "truncated": len(priority) > limit,
        "counts": {
            "drift_issues": len(card["drift"]["issues"]),
            "drift_advisory": card["drift"]["advisory"]["count"],
            "links": len(card["links"]),
            "master": len(card["master"]),
            "findings": len(card["findings"]),
            "unplaced": card["unplaced"]["count"],
            "question_links": len(card["questions"]["broken_links"]),
            "questions_stale": len(card["questions"]["stale"]),
            "questions_answered": len(card["questions"]["answered"]),
            "pending_proposals": pending,
            "sync_conflicts": len(open_conflicts),
            "priority_total": len(priority),
        },
    }
    if skip_links:
        # Ключ появляется ТОЛЬКО когда есть о чём сообщить: полная карточка
        # обязана остаться байт в байт прежней (`tests/cli/test_ctx.py`
        # пришпиливает набор ключей `meta`), да и в контекст агента лишние
        # байты идут за токены. Читать — через `meta.get("not_collected", [])`.
        meta["not_collected"] = [_SECTION_LINKS]

    return {
        "card": card,
        "priority": priority[:limit],
        "navigation": {
            "applicable_skills": _curator_skills(include_bodies=include_skill_bodies),
            "next_actions": list(_NEXT_ACTIONS),
            "success_criteria": list(_SUCCESS_CRITERIA),
        },
        "meta": meta,
    }
