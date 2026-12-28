"""Stories list, detail, AI-generation flow (COD-068, COD-069)."""

from __future__ import annotations

import json
import re
from collections import Counter
from typing import TYPE_CHECKING, NotRequired, TypedDict
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Request

from cod_doc.api.deps import ProjectDb
from cod_doc.domain.ids import ProjectId
from cod_doc.services.serializers import PersonaRefPayload

if TYPE_CHECKING:
    from datetime import datetime
    from pathlib import Path

    from cod_doc.domain.entities import StorySection

from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from cod_doc.api.deps import get_config, get_project
from cod_doc.api.web.assist_ui import SCREEN_STORIES_LIST, assist_target
from cod_doc.api.web.assist_view import page_action, subject_sessions
from cod_doc.api.web.back_nav import back_nav, entity_labels, natural_key
from cod_doc.api.web.dates import coerce
from cod_doc.api.web.markdown import render_inline
from cod_doc.api.web.prose_links import ProseLinks
from cod_doc.api.web.relations import relations_panel
from cod_doc.api.web.sorting import PRIORITY_RANK, SortKey, SortSpec, rank_of, sort_state
from cod_doc.api.web.templates_env import templates
from cod_doc.config import Config
from cod_doc.domain.entities import (
    PersonaKind,
    Priority,
    UserStoryStatus,
)
from cod_doc.services import ai_generate, doc_privacy, llm_privacy, persona_lookup, trace_service
from cod_doc.services import plan_service as plans
from cod_doc.services import story_service as stories
from cod_doc.services.ai_text import AIBackendError
from cod_doc.services.story_status_machine import (
    ALLOWED_TRANSITIONS,
    REASON_REQUIRED,
    STATUS_LABELS,
    StoryStatusError,
)

router = APIRouter()


def _gather_master_text(session: Session, project_id: ProjectId, slug: str, cfg: Config) -> str:
    """Read the project's MASTER.md as docs-source for story generation.

    Закрытый от модели MASTER.md — ``AIBackendError`` с причиной.
    """
    entry = get_project(slug).entry
    if not entry.master_path.exists():
        return ""
    policy = doc_privacy.policy_for(session, project_id, cfg)
    why = doc_privacy.file_gate(session, project_id, entry.root, policy)(entry.master_path)
    if why:
        raise AIBackendError(f"{entry.master_md} закрыт от модели ({why}).")
    return entry.master_path.read_text(encoding="utf-8", errors="replace")


def _last_gen_path(slug: str) -> Path:
    """Per-project marker file for the last story-generation time."""

    proj = get_project(slug)
    return proj.entry.cod_doc_dir / "story_last_gen.json"


def _read_last_gen(slug: str) -> datetime | None:
    """Return the timestamp of the last successful story generation, or None."""
    import json
    from datetime import datetime

    path = _last_gen_path(slug)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
        return coerce(datetime.fromisoformat(data["last_at"]))
    except Exception:
        return None


def _write_last_gen(slug: str) -> None:
    """Stamp the marker file — called after a successful generation."""
    import json
    from datetime import UTC, datetime

    path = _last_gen_path(slug)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"last_at": datetime.now(UTC).isoformat()}))


# Splits a narrative back into its semantic parts so the UI can render them with
# hierarchy instead of a wall of text. The canonical shape we emit is
# "[Section-N.M Title] As a Role, I want X, so that Y" — but the model does
# occasionally drop the section header or use "As an", so the framing is
# optional and both articles are accepted.
#
# ADO-144: раньше здесь был один английский регекс, и на русском корпусе он не
# срабатывал ни разу — карточки уходили в сырой абзац, а секция (которая тогда
# выводилась из `id_hint`) не выводилась вообще. Теперь это список паттернов:
# побеждает первый совпавший, ни один не совпал — прежний честный fallback в
# `raw`. Порядок значим только тем, что английский паттерн стоит первым как
# исторически основной; пересечений между языками нет.
# ADO-164: форма `\s(?P<want>…)` в обоих паттернах — не стиль, а стоимость
# разбора. Разделитель между «I want» / «я хочу» и телом — ровно один `\s`,
# дальше пробелы забирает само тело (оно всё равно проходит `.strip()`).
# Пока там стоял `\s+`, пробельный прогон могли поделить и квантор, и тело:
# на каждый из k способов деления движок заново сканировал хвост, то есть
# O(n·k). Замер на «Как роль, я хочу » + 8000 пробелов: 215 мс (EN) и 333 мс
# (RU) против 0.06 / 0.08 мс после правки; на 60 000 — больше пяти секунд
# против 0.4 / 0.6 мс. Хендлер синхронный, так что это был отказ в
# обслуживании ровно на одну историю в БД.
#
# То же в русском мосте: `\s*,?\s*` — два пересекающихся квантора вокруг
# необязательной запятой. Заменён на один класс `[\s,]*`, а тело обязано
# закончиться на не-пробел и не-запятую (`.*?[^\s,]`) — тогда мост
# принадлежит мосту, и делить нечего. Английскому мосту это не нужно:
# там запятая обязательна и служит якорем.
#
# Разбор при этом тождественный: проверено на корпусе из 11 формулировок
# (обе формулы, перенос строки, запятая внутри тела, отсутствие запятой
# перед «чтобы», кратные пробелы) — все 11 дают те же группы после `.strip()`.
_NARRATIVE_PATTERNS = (
    # EN: "[US-1.1 Title] As a Role, I want X, so that Y"
    re.compile(
        r"^\s*"
        r"(?:\[\s*(?P<header>[^\]]+)\]\s*)?"  # optional [Section-N.M Title]
        r"(?:As an?\s+(?P<role>[^,]+?),\s*)?"  # optional "As a/an Role,"
        r"I want\s(?P<want>.+?)"
        r",\s*so that\s+(?P<so_that>.+)$",
        re.IGNORECASE | re.DOTALL,
    ),
    # RU: «[US-1.1 Заголовок] Как <роль>, я хочу <X>, чтобы <Y>».
    #
    # Необязательны три вещи, и каждая — по живому корпусу, а не из
    # вежливости к грамматике:
    #
    # 1. Префикс «Как <роль>,» — роль хранится рёбрами acted_by
    #    и рисуется чипом; в прозе её дублируют редко.
    # 2. Местоимение «я». Это не стилистика: в корпусе cod-doc ВСЕ 31
    #    нарратива начинаются прямо с «хочу …». Пока «я» было обязательным,
    #    русский паттерн разбирал 0 из 31 — то есть ADO-144 чинил ровно ту
    #    поломку, ради которой писался, и не чинил. Тесты этого не видели:
    #    все их примеры написаны в полной форме «Как роль, я хочу X, чтобы Y».
    #    Поймалось только показом страницы в браузере.
    # 3. Запятая перед «чтобы», и она же допустима сразу после «хочу»
    #    («хочу, чтобы X, чтобы Y» — US-029).
    #
    # После правки разбирается 29 из 31. Оставшиеся два (US-024, US-025)
    # пользуются «для …» вместо «чтобы» — у них честный fallback в `raw`.
    # Ветку под «для» намеренно не заводим: это предлог, который стоит в
    # середине почти каждого предложения, и угадывание по нему даст мусор
    # вместо разбора.
    re.compile(
        r"^\s*"
        r"(?:\[\s*(?P<header>[^\]]+)\]\s*)?"
        r"(?:Как\s+(?P<role>[^,]+?),\s*)?"
        r"(?:я\s+)?хочу[\s,](?P<want>.*?[^\s,])"
        r"[\s,]*чтобы\s+(?P<so_that>.+)$",
        re.IGNORECASE | re.DOTALL,
    ),
)

# ADO-164, вторая половина: потолок длины входа.
#
# Паттерны выше теперь линейны, так что потолок — не лечение, а страховка:
# `_parse_narrative` зовётся на каждую историю списка и повторно в анализе
# секции, а `story_create` открыт на MCP-поверхности, то есть длину
# `narrative` не ограничивает ничто. Любая будущая правка регекса, вернувшая
# перекрывающиеся кванторы, упрётся в потолок вместо того, чтобы вешать
# синхронный хендлер.
#
# 4096 при живом корпусе в 31 историю с самым длинным нарративом в 302
# символа (avg 181) — тринадцатикратный запас. Выше потолка возвращается тот
# же честный fallback в `raw`, что и при несовпадении паттерна: новых
# состояний UI не появляется.
_MAX_NARRATIVE_PARSE = 4096

# Header inside the brackets is sometimes "US-1.1 Title", sometimes just "Title".
_HEADER_SPLIT = re.compile(r"^([A-Z]{2,5}-?\d+(?:\.\d+)?)\s+(.+)$")


def _parse_narrative(text: str) -> dict[str, str]:
    """Split a user-story narrative into header / role / want / so_that.

    Returns the empty-string default for any part the parser cannot find;
    the template falls back to ``raw`` when the parse fails entirely.
    """
    if not text:
        return {"raw": "", "id_hint": "", "title": "", "role": "", "want": "", "so_that": ""}
    if len(text) > _MAX_NARRATIVE_PARSE:
        return {"raw": text, "id_hint": "", "title": "", "role": "", "want": "", "so_that": ""}
    m = next((hit for p in _NARRATIVE_PATTERNS if (hit := p.match(text))), None)
    if not m:
        return {"raw": text, "id_hint": "", "title": "", "role": "", "want": "", "so_that": ""}
    header = (m.group("header") or "").strip()
    id_hint = ""
    title = header
    hm = _HEADER_SPLIT.match(header)
    if hm:
        id_hint = hm.group(1)
        title = hm.group(2).strip()
    return {
        "raw": text,
        "id_hint": id_hint,
        "title": title,
        "role": (m.group("role") or "").strip(),
        "want": (m.group("want") or "").strip(),
        "so_that": (m.group("so_that") or "").strip(),
    }


# Stable palette for persona chips — assigned by hash so the same persona keeps
# the same colour across renders. Aligned with the design-token CSS variables.
_PERSONA_HUES = ("accent", "purple", "success", "warning", "danger")


def _persona_hue(persona: str) -> str:
    if not persona:
        return _PERSONA_HUES[0]
    return _PERSONA_HUES[sum(ord(c) for c in persona) % len(_PERSONA_HUES)]


# ── Stories list ───────────────────────────────────────────────────────


# US-1.x → "1", US-1 → "1", anything else → "".
_SECTION_PREFIX = re.compile(r"^([A-Z]{2,5}-?)(\d+)(?:\.\d+)?")

# Ключ корзины для историй без секции. Один и тот же во всех местах: раньше
# список писал "?", а роут анализа сравнивал сырую "" — из-за этого анализ
# несекционированной группы не мог совпасть ни с одной историей и всегда давал
# 404. Теперь сентинел один.
NO_SECTION = "_none"


def _section_of(id_hint: str) -> str:
    """Legacy-фолбэк: секция из id в прозе нарратива (`[US-1.1 …]`).

    ADO-143 сделал секцию хранимой. Этот вывод оставлен только для историй,
    которым секцию ещё не проставили: если у истории есть ``section_id``, он не
    используется вовсе.
    """
    m = _SECTION_PREFIX.match(id_hint or "")
    return m.group(2) if m else ""


# ADO-140: ключи сортировки карточек внутри группы; с WUI-006 — общий
# механизм `sorting` (появилось направление `dir`). Неизвестное значение
# ранга уезжает в конец.
_STATUS_RANK: dict[str, int] = {s.value: i for i, s in enumerate(UserStoryStatus)}
STORY_SORT = SortSpec(
    keys={
        "id": SortKey("id", lambda s: natural_key(s["story_id"])),
        "priority": SortKey("priority", lambda s: rank_of(PRIORITY_RANK, s["priority"])),
        "status": SortKey("status", lambda s: rank_of(_STATUS_RANK, s["status"])),
        "updated": SortKey("updated", lambda s: s["last_updated"], desc_first=True),
    },
    default="id",
    tiebreak=lambda s: natural_key(s["story_id"]),
)


class PersonaChip(PersonaRefPayload):
    hue: str


class StoryCard(TypedDict):
    story_id: str
    persona: str
    persona_hue: str
    acted_by: list[PersonaChip]
    concerns: list[PersonaChip]
    tags: list[str]
    narrative: str
    parsed: dict[str, str]
    section: str
    status: str
    status_label: str
    priority: str
    tasks_total: int
    tasks_done: int
    plan_scopes: list[str]
    last_updated: str
    mark: NotRequired[str]


class StoryGroup(TypedDict):
    key: str
    label: str
    hue: str
    stories: list[StoryCard]
    summary: dict[str, object] | None
    collapsed: NotRequired[bool]
    module: NotRequired[StorySection | None]
    analyzable: NotRequired[bool]
    meta: NotRequired[str]


class GroupMeta(TypedDict):
    label: str
    hue: str
    kind: str


class StatusCount(TypedDict):
    status: str
    label: str
    count: int


class ContextDoc(TypedDict):
    doc_key: str
    type: str
    status: str
    updated_at: datetime | None
    is_fresh: bool


def _status_meta(items: list[StoryCard]) -> str:
    """Сводка статусов группы для свёрнутого заголовка: «черновик 4 · готова к работе 18».

    Правило масштаба 1 (доска «Ledger · Масштаб»): у Restate до 55 историй в
    секции, и свёрнутая группа обязана сказать, что внутри, без раскрытия.
    Порядок — по рангу статуса, а не по частоте: строки не прыгают между
    рендерами.
    """
    return " · ".join(f"{c['label']} {c['count']}" for c in _status_counts(items))


def _status_counts(items: list[StoryCard]) -> list[StatusCount]:
    """Встретившиеся состояния историй со счётчиком, по порядку пути истории."""
    counts = Counter(item["status"] for item in items)
    return [
        {"status": s.value, "label": STATUS_LABELS[s], "count": counts[s.value]}
        for s in UserStoryStatus
        if counts[s.value]
    ]


#: Подпись кнопки перехода — по цели; у возвратов, где цель значит другое, своя.
_ACTION_LABELS = {
    UserStoryStatus.DRAFT: "В черновик",
    UserStoryStatus.READY: "Готова к работе",
    UserStoryStatus.IN_PROGRESS: "В работу",
    UserStoryStatus.IN_REVIEW: "На приёмку",
    UserStoryStatus.ACCEPTED: "Принять",
    UserStoryStatus.DELIVERED: "Доставлена",
    UserStoryStatus.DEFERRED: "Отложить",
}
_RETURN_LABELS = {
    UserStoryStatus.IN_PROGRESS: "Вернуть в работу",
    UserStoryStatus.ACCEPTED: "Снять доставку",
}


def _transitions(status: UserStoryStatus) -> list[dict[str, object]]:
    """Кнопки страницы истории: все переходы из ``status``."""
    out: list[dict[str, object]] = []
    for target in ALLOWED_TRANSITIONS[status]:
        needs_reason = (status, target) in REASON_REQUIRED
        out.append(
            {
                "status": target.value,
                "label": (_RETURN_LABELS if needs_reason else _ACTION_LABELS)[target],
                "needs_reason": needs_reason,
            }
        )
    return out


# PER-009: на карточке чипами — только теги рынка и юрформы (RFC 42 §3.3).
_BOARD_TAG_PREFIXES = ("market:", "legal:")
_MARK_CONCERNS = "касается"
_MARK_SYSTEM_RULE = "правило системы"
_NO_ROLE = "Без роли"


def _persona_groups(
    enriched: list[StoryCard], *, actors_only: bool, by_title: bool
) -> list[StoryGroup]:
    """Группы ``?group_by=persona`` по рёбрам acted_by/concerns (RFC 42 §3.5).

    История — в группе каждого исполнителя и (без ``actors_only``) каждого
    адресата, во второй — копией с пометкой «касается» или, если исполнитель —
    правило системы, «правило системы». История без рёбер — в группе
    «Без роли» (текста роли нет с PER-015).

    Порядок: ``everyone`` первой, ``system`` последней; между ними по числу
    историй-исполнителей или по алфавиту при ``by_title``.
    """
    buckets: dict[str, list[StoryCard]] = {}
    meta: dict[str, GroupMeta] = {}
    actors: dict[str, int] = {}

    def place(label: str, hue_key: str, kind: str, story: StoryCard) -> str:
        key = label.casefold()
        if kind or key not in meta:  # роль справочника перекрывает одноимённую строку
            meta[key] = {"label": label, "hue": _persona_hue(hue_key), "kind": kind}
        buckets.setdefault(key, []).append(story)
        return key

    for st in enriched:
        if not (st["acted_by"] or st["concerns"]):
            place(_NO_ROLE, "", "", st)
            continue
        for p in st["acted_by"]:
            key = place(p["title"], p["key"], p["kind"], st)
            actors[key] = actors.get(key, 0) + 1
        if actors_only:
            continue
        system = any(p["kind"] == PersonaKind.SYSTEM for p in st["acted_by"])
        mark = _MARK_SYSTEM_RULE if system else _MARK_CONCERNS
        for p in st["concerns"]:
            place(p["title"], p["key"], p["kind"], {**st, "mark": mark})

    pin = {PersonaKind.EVERYONE.value: 0, PersonaKind.SYSTEM.value: 2}

    def order(key: str) -> tuple[int, int, str]:
        return (pin.get(meta[key]["kind"], 1), 0 if by_title else -actors.get(key, 0), key)

    return [
        {
            "key": key,
            "label": meta[key]["label"],
            "hue": meta[key]["hue"],
            # «Правила системы» — сводный список: правила и так видны у адресатов (§3.6).
            "collapsed": meta[key]["kind"] == PersonaKind.SYSTEM,
            "stories": buckets[key],
            "summary": None,
        }
        for key in sorted(buckets, key=order)
    ]


@router.get("/p/{slug}/stories", response_class=HTMLResponse)
def stories_list(
    request: Request,
    slug: str,
    db: ProjectDb,
    group_by: str = "section",
    group_order: str = "count",
    actors_only: bool = False,
    tag: str = "",
    status: str = "",
) -> HTMLResponse:
    """Stories list with parsed narratives, task counts, plan chips, grouping.

    ``group_by`` ∈ {section, persona, none}: section groups by the story's
    stored section (ADO-143), persona by acted_by/concerns edges (PER-009,
    ``_persona_groups``; ``group_order`` ∈ {count, title}, ``actors_only``);
    none shows a single flat grid. ``tag`` keeps only stories with that tag,
    ``status`` — only stories in that state.

    ``sort`` ∈ {id, priority, status, updated} (+ ``dir``) orders cards
    **inside** each group (ADO-140, WUI-006); an unknown value falls back
    to ``id``.
    """
    from cod_doc.services import doc_service as docs_svc

    proj = get_project(slug)
    session, project_db_id = db
    rows = stories.list_for_project(session, project_db_id)

    # Doc-context hints: which docs the AI will see + which are newer than the
    # last generation, so the user can spot stale / missing context BEFORE
    # spending tokens.
    last_gen = _read_last_gen(slug)
    context_docs: list[ContextDoc] = []
    context_docs_fresh = 0
    for d in docs_svc.list_for_project(session, project_db_id):
        updated = coerce(d.last_updated)
        is_fresh = bool(last_gen and updated and updated > last_gen)
        if is_fresh:
            context_docs_fresh += 1
        context_docs.append(
            {
                "doc_key": d.doc_key,
                "type": str(d.type),
                "status": str(d.status),
                "updated_at": d.last_updated,
                "is_fresh": is_fresh,
            }
        )

    # Group docs by type for the inventory display — each bucket pairs with a
    # role label from doc_type_guides so the user knows what that type is FOR.
    # Sort buckets in priority order: types that materially help story
    # generation (vision, architecture, module-spec, guide) come first.
    _type_priority = {
        "vision": 1,
        "architecture": 2,
        "module-spec": 3,
        "module-subdoc": 4,
        "guide": 5,
        "standard": 6,
        "adr": 7,
        "decision": 8,
        "execution-plan": 9,
        "user-story": 10,
        "open-question": 11,
        "execution-log": 12,
        "task-section": 13,
        "redirect": 14,
        # ADO-015: corpus types. Placed by how much they help story generation —
        # `capability` sits high because it states what the product can do.
        "capability": 4,
        "design": 6,
        "research": 11,
        "analysis": 11,
        "plan": 12,
        "audit": 15,
        "audit-report": 16,
        "journal": 17,
    }
    _type_roles = {
        "vision": "Strategic intent — purpose, audience, goals.",
        "architecture": "System structure, components, technology choices.",
        "module-spec": "Implementation-grade module details, interfaces, data model.",
        "module-subdoc": "Deep dive into one aspect of a module.",
        "guide": "How-to walkthroughs and onboarding.",
        "standard": "Normative rules and conventions.",
        "adr": "Architecture Decision Records.",
        "decision": "Single design / product choices.",
        "execution-plan": "Multi-task initiative plans.",
        "user-story": "User-facing requirements.",
        "open-question": "Unresolved technical questions.",
        "execution-log": "Chronological journal of shipped work.",
        "task-section": "Coherent groups of implementation tasks.",
        "redirect": "Stubs pointing at canonical homes.",
        "capability": "What the product can do, end to end, per surface.",
        "design": "How one feature will be built, before it is built.",
        "research": "Surveys of an unfamiliar area ahead of a decision.",
        "analysis": "Evidence examined, with the conclusion it supports.",
        "plan": "What will be done, in what order, by when.",
        "audit": "Systematic inspections and their findings.",
        "audit-report": "Close-out of an audit or a plan section.",
        "journal": "Dated running log kept by a person or an agent.",
    }
    by_type: dict[str, list[ContextDoc]] = {}
    for context_doc in context_docs:
        by_type.setdefault(context_doc["type"], []).append(context_doc)
    # Sort docs within each type bucket by recency, then put fresh ones first.
    # Two-pass with a stable sort: the second pass becomes the primary key.
    for type_docs in by_type.values():
        type_docs.sort(
            key=lambda x: x["updated_at"].isoformat() if x["updated_at"] else "", reverse=True
        )
        type_docs.sort(key=lambda x: not x["is_fresh"])

    context_types: list[dict[str, object]] = [
        {
            "type": t,
            "role": _type_roles.get(t, ""),
            "docs": by_type[t],
            "fresh_count": sum(1 for d in by_type[t] if d["is_fresh"]),
        }
        for t in sorted(by_type.keys(), key=lambda x: _type_priority.get(x, 99))
    ]

    # Coverage cache — populated by POST /stories/coverage/analyze, displayed
    # inline so the user can see prior recommendations without re-running.
    coverage_path = proj.entry.cod_doc_dir / "context_coverage.json"
    coverage: object = None
    if coverage_path.exists():
        try:
            coverage = json.loads(coverage_path.read_text())
        except Exception:
            coverage = None

    # ADO-143: реестр секций проекта. Один запрос, дальше только словари —
    # раскладка по бакетам и порядок групп берутся отсюда, а не из прозы.
    section_rows = stories.list_sections(session, project_db_id)
    section_keys: dict[int, str] = {
        sec.row_id: sec.key for sec in section_rows if sec.row_id is not None
    }
    section_order: dict[str, int] = {sec.key: sec.position for sec in section_rows}
    section_by_key = {sec.key: sec for sec in section_rows}

    # PER-009: роли и теги всех историй — по запросу на проект, не на историю.
    edges = stories.role_labels(session, project_id=project_db_id, stories=rows)
    tags_of = stories.tags_by_story(session, project_id=project_db_id)

    # Lookups for task counts + the set of plans linked tasks live in.
    # One pass per story — N+1, but story counts in real projects are small.
    enriched: list[StoryCard] = []
    for s in rows:
        story_tags = tags_of.get(s.story_id, [])
        if tag and tag not in story_tags:
            continue
        story_edges = edges[s.story_id]
        linked = (
            stories.list_tasks(session, s.story_id, project_id=project_db_id) if s.row_id else []
        )
        tasks_total = len(linked)
        tasks_done = sum(1 for t in linked if t.status == "done")
        plan_ids_seen: set[int] = set()
        plan_scopes: list[str] = []
        for t in linked:
            if t.plan_id in plan_ids_seen:
                continue
            plan_ids_seen.add(t.plan_id)
            plan = plans.get_for_project(session, t.plan_id, project_id=project_db_id)
            if plan is not None and plan.scope:
                plan_scopes.append(plan.scope)

        parsed = _parse_narrative(s.narrative)
        # ADO-143: хранимая секция — источник истины. Вывод из прозы остаётся
        # только для историй, которым секцию ещё не проставили.
        section = section_keys.get(s.section_id) if s.section_id else None
        if section is None:
            legacy = _section_of(parsed.get("id_hint", ""))
            section = legacy or NO_SECTION

        enriched.append(
            {
                "story_id": s.story_id,
                "persona": story_edges["persona"],
                "persona_hue": _persona_hue(story_edges["persona"]),
                "acted_by": [{**p, "hue": _persona_hue(p["key"])} for p in story_edges["acted_by"]],
                "concerns": [{**p, "hue": _persona_hue(p["key"])} for p in story_edges["concerns"]],
                "tags": [t for t in story_tags if t.startswith(_BOARD_TAG_PREFIXES)],
                "narrative": s.narrative,
                "parsed": parsed,
                "section": section,
                "status": str(s.status),
                "status_label": STATUS_LABELS[s.status],
                "priority": str(s.priority),
                "tasks_total": tasks_total,
                "tasks_done": tasks_done,
                "plan_scopes": plan_scopes,
                "last_updated": s.last_updated.isoformat() if s.last_updated else "",
            }
        )

    # Счётчики — до фильтра по состоянию: чипы показывают, куда ещё можно перейти.
    status_counts = _status_counts(enriched)
    total = len(enriched)
    if status:
        enriched = [s for s in enriched if s["status"] == status]

    # Build groups for the template — always emit a sorted list so the order
    # is deterministic across renders.
    from cod_doc.services import section_summary_service as summaries

    summary_path = proj.entry.cod_doc_dir / "section_summaries.json"
    sort = sort_state(request, STORY_SORT)
    groups: list[StoryGroup] = []
    if group_by == "persona":
        groups = _persona_groups(enriched, actors_only=actors_only, by_title=group_order == "title")
        for grp in groups:
            grp["stories"] = sort.apply(grp["stories"])
    elif group_by == "none":
        groups = [
            {
                "key": "",
                "label": "",
                "hue": "accent",
                "stories": sort.apply(enriched),
                "summary": None,
            }
        ]
    else:  # section (default)
        section_bucket: dict[str, list[StoryCard]] = {}
        for st in enriched:
            section_bucket.setdefault(st["section"], []).append(st)

        def _group_sort_key(k: str) -> tuple[int, int, str]:
            """Порядок групп: заведённые секции по position, потом legacy-числа
            из прозы, и последней — корзина без секции."""
            if k == NO_SECTION:
                return (2, 0, "")
            if k in section_order:
                return (0, section_order[k], k)
            return (1, int(k) if k.isdigit() else 0, k)

        # Load all section summaries in one pass (cheap JSON read).
        section_map = {sec: [s["story_id"] for s in items] for sec, items in section_bucket.items()}
        loaded_summaries = summaries.load_all(summary_path, section_map)

        for key in sorted(section_bucket.keys(), key=_group_sort_key):
            if key == NO_SECTION:
                label = "No section"
            elif key in section_by_key:
                label = section_by_key[key].title
            else:
                label = f"Section {key}"
            summary = loaded_summaries.get(key)
            groups.append(
                {
                    "key": key,
                    "label": label,
                    "module": section_by_key.get(key),
                    # Корзина без секции не анализируется ИИ: у неё нет темы,
                    # это просто «ещё не разложено».
                    "analyzable": key != NO_SECTION,
                    "hue": "accent",
                    "stories": sort.apply(section_bucket[key]),
                    "summary": (
                        {
                            "text": summary.text,
                            "generated_at": summary.generated_at,
                            "stale": summary.stale,
                        }
                        if summary
                        else None
                    ),
                }
            )

    for grp in groups:
        grp["meta"] = _status_meta(grp["stories"])

    def board_href(**changes: str | None) -> str:
        """Ссылка доски с текущими параметрами (sort, group_by…) и правкой ``changes``;
        ``None`` снимает параметр."""
        params = {**sort.params, **changes}
        query = urlencode({k: v for k, v in params.items() if v is not None})
        return f"{sort.path}?{query}" if query else sort.path

    return templates.TemplateResponse(
        request,
        "project/stories_list.html",
        {
            "assist_target": assist_target(screen=SCREEN_STORIES_LIST),
            "project": {"name": proj.entry.name},
            "stories": enriched,
            "groups": groups,
            "group_by": group_by if group_by in ("section", "persona", "none") else "section",
            "sort": sort,
            "group_order": "title" if group_order == "title" else "count",
            "actors_only": actors_only,
            "tag": tag,
            "board_href": board_href,
            "status": status,
            "status_counts": status_counts,
            "totals": {"stories": total},
            "context_docs": context_docs,
            "context_docs_fresh": context_docs_fresh,
            "context_types": context_types,
            "coverage": coverage,
            "last_gen_at": last_gen,
        },
    )


# ── AI: generate stories from docs ─────────────────────────────────────


@router.post("/p/{slug}/stories/generate", response_class=HTMLResponse)
def stories_generate(
    request: Request,
    slug: str,
    db: ProjectDb,
    intent: str = Form(""),
) -> Response:
    """Run the AI generator over MASTER.md, return a draft-preview fragment."""
    proj = get_project(slug)
    session, project_db_id = db
    cfg = get_config()
    catalog = _persona_catalog(session, project_db_id)

    try:
        docs_text = _gather_master_text(session, project_db_id, slug, cfg)
        drafts, meta = ai_generate.generate_stories(
            docs_text, cfg=cfg, intent=intent, personas=catalog
        )
        if catalog:
            ai_generate.resolve_story_roles(session, project_db_id, drafts)
        notice = f"{len(drafts)} stories proposed — review and save."
        trace_service.record(
            session,
            model=meta.model,
            input_tokens=meta.input_tokens,
            output_tokens=meta.output_tokens,
            duration_ms=meta.duration_ms,
            tool_calls=[{"name": "generate_stories"}],
        )
        session.commit()
        # Stamp the marker so the next stories-list render can highlight which
        # docs have changed since the AI last "saw" the project.
        _write_last_gen(slug)
    except AIBackendError as exc:
        drafts = []
        notice = f"AI error: {exc}"
        trace_service.record(session, model=cfg.model, error=str(exc))
        session.commit()

    return _drafts_fragment(request, proj.entry.name, catalog, drafts, notice)


def _persona_catalog(session: Session, project_id: ProjectId) -> list[tuple[str, str, str]]:
    """Справочник ролей ``(key, title, kind)`` по названию — для промпта и выбора в форме."""
    personas = persona_lookup.all_for_project(session, project_id)
    return sorted(((p.key, p.title, p.kind) for p in personas), key=lambda p: p[1].casefold())


def _drafts_fragment(
    request: Request,
    project_name: str,
    catalog: list[tuple[str, str, str]],
    drafts: list[ai_generate.StoryDraft],
    notice: str,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "_frag/story_drafts.html",
        {
            "project": {"name": project_name},
            "catalog": catalog,
            "drafts": drafts,
            "notice": notice,
        },
    )


@router.post("/p/{slug}/stories/save", response_class=HTMLResponse)
async def stories_save(
    request: Request,
    slug: str,
    db: ProjectDb,
) -> Response:
    """Persist the selected story drafts."""
    proj = get_project(slug)
    session, project_db_id = db
    form = await request.form()

    selected = set(form.getlist("selected"))
    # В режиме справочника поля persona в форме нет — роли идут в acted_by-<i>/concerns-<i>.
    # Без справочника текст persona идёт в acted_by как имя роли: create откажет с
    # подсказкой завести справочник (PER-015), черновик вернётся с причиной.
    personas = form.getlist("persona")
    narratives = form.getlist("narrative")
    priorities = form.getlist("priority")
    acc_blobs = form.getlist("acceptance")

    saved = 0
    skipped: list[ai_generate.StoryDraft] = []
    for i, narrative in enumerate(narratives):
        if str(i) not in selected:
            continue
        persona = str(personas[i]).strip() if i < len(personas) else ""
        priority = str(priorities[i]) if i < len(priorities) else "medium"
        acc_text = acc_blobs[i] if i < len(acc_blobs) else ""
        acceptance = [ln.strip() for ln in str(acc_text).splitlines() if ln.strip()]
        acted_by = [str(k) for k in form.getlist(f"acted_by-{i}")] or ([persona] if persona else [])
        concerns = [str(k) for k in form.getlist(f"concerns-{i}")]
        # COD-071: savepoint per draft so a single bad row doesn't roll
        # back the previously-created stories in this batch.
        try:
            with session.begin_nested():
                story_id = stories.next_story_id(session, project_db_id)
                stories.create(
                    session,
                    project_id=project_db_id,
                    story_id=story_id,
                    acted_by=acted_by,
                    concerns=concerns,
                    narrative=str(narrative).strip(),
                    priority=Priority(priority),
                    author="human:web",
                    status=UserStoryStatus.DRAFT,
                    acceptance=acceptance,
                    reason="ai-generate",
                )
        except Exception as exc:  # PER-014: пропуск виден с причиной, а не молча
            skipped.append(
                ai_generate.StoryDraft(
                    persona=persona,
                    narrative=str(narrative),
                    priority=priority,
                    acceptance=acceptance,
                    acted_by=acted_by,
                    concerns=concerns,
                    marks=[f"не сохранено: {exc}"],
                )
            )
            continue
        saved += 1
    session.commit()
    if skipped:
        notice = f"{saved} saved, {len(skipped)} skipped — fix and save again."
        catalog = _persona_catalog(session, project_db_id)
        return _drafts_fragment(request, proj.entry.name, catalog, skipped, notice)
    url = f"/p/{proj.entry.name}/stories?saved={saved}"
    if request.headers.get("HX-Request", "").lower() == "true":
        return Response(status_code=204, headers={"HX-Redirect": url})
    return RedirectResponse(url=url, status_code=303)


# ── Story detail + task generation (COD-069) ──────────────────────────


@router.get("/p/{slug}/stories/{story_id}", response_class=HTMLResponse)
def story_show(
    request: Request,
    slug: str,
    story_id: str,
    db: ProjectDb,
) -> HTMLResponse:
    proj = get_project(slug)
    session, project_db_id = db
    story = stories.get(session, story_id, project_id=project_db_id)
    if story is None:
        raise HTTPException(404, f"Story не найдена: {story_id}")
    assert story.row_id is not None
    roles = stories.role_labels(session, project_id=project_db_id, stories=[story])[story.story_id]

    acceptance = stories.list_acceptance(session, story_id, project_id=project_db_id)
    linked_tasks = stories.list_tasks(session, story_id, project_id=project_db_id)
    story_order = sorted(
        (s.story_id for s in stories.list_for_project(session, project_db_id)),
        key=natural_key,
    )
    # ADO-142: в критериях живые указатели (`#257`, пути к файлам, ключи
    # задач) — ссылки, если цель существует; иначе текст.
    prose = ProseLinks.build(
        session,
        project_db_id,
        slug=proj.entry.name,
        repo_url=Config.project_repo_url(proj.entry.name),
        root=proj.entry.root,
        texts=(a.criterion for a in acceptance),
    )
    return templates.TemplateResponse(
        request,
        "project/story_show.html",
        {
            "project": {"name": proj.entry.name},
            "story": {
                "story_id": story.story_id,
                "persona": roles["persona"],
                "narrative": story.narrative,
                "status": story.status.value,
                "status_label": STATUS_LABELS[story.status],
                "transitions": _transitions(story.status),
                "priority": story.priority.value,
                "roles": roles,
                "tags": stories.get_tags(session, project_id=project_db_id, story_id=story_id),
            },
            "acceptance": [
                {
                    "position": a.position,
                    "criterion": a.criterion,
                    "criterion_html": prose.apply(render_inline(a.criterion)),
                    "met": a.met,
                    "superseded_by": a.superseded_by,
                }
                for a in acceptance
            ],
            "linked_tasks": [
                {
                    "task_id": t.task_id,
                    "title": t.title,
                    "status": t.status.value,
                }
                for t in linked_tasks
            ],
            "rel_panel": relations_panel(
                session, project_db_id, proj.entry.name, f"story:{story.story_id}"
            ),
            "assist_target": assist_target(
                "story",
                story.story_id,
                title=story.narrative.splitlines()[0] if story.narrative else "",
            ),
            "assist_sessions": subject_sessions(
                request, session, project_db_id, slug, "story", story.story_id
            ),
            # ASI-071: «Задачи по истории» — ход generate вместо прямой записи (ADO-147)
            "assist_tasks": page_action(
                request, session, project_db_id, slug, "story", story.story_id, "tasks"
            ),
            "plan_scopes": plans.plan_scopes(session, project_db_id),
            "linked_done": sum(1 for t in linked_tasks if t.status.value == "done"),
            "linked_total": len(linked_tasks),
            "nav": back_nav(
                request,
                proj.entry.name,
                tab="stories",
                order=story_order,
                current=story.story_id,
                href=lambda key: f"/p/{proj.entry.name}/stories/{key}",
                entity_label=entity_labels(session, project_db_id),
            ),
        },
    )


@router.post(
    "/p/{slug}/stories/coverage/analyze",
    response_class=HTMLResponse,
)
def stories_coverage_analyze(
    request: Request,
    slug: str,
    db: ProjectDb,
) -> Response:
    """Run AI coverage analysis over the project's doc inventory.

    Returns a fragment with structured recommendations:
    {"summary": str, "gaps": [str], "strengths": [str], "recommendation": str}
    The result is cached in ``.cod-doc/context_coverage.json`` so subsequent
    page loads can render it without re-running the AI call.
    """
    from cod_doc.services import doc_service as docs_svc
    from cod_doc.services.ai_text import _call_lite_raw

    proj = get_project(slug)
    session, project_db_id = db
    cfg = get_config()

    # Опись уходит модели: документ под llm-ignore, restricted или с меткой, которой
    # эта версия не знает, в неё не попадает — тот же отказ, что у ассистента.
    policy = doc_privacy.policy_for(session, project_db_id, cfg)
    closed = doc_privacy.doc_gate(session, project_db_id, policy)
    inventory_lines = []
    for d in docs_svc.list_for_project(session, project_db_id):
        if closed(d):
            continue
        preamble = llm_privacy.cut(policy, d.preamble or "", 120).replace("\n", " ")
        inventory_lines.append(f"- [{d.type}] {d.doc_key}: {d.title} — {preamble}")
    inventory = "\n".join(inventory_lines) or "(no documents)"

    prompt = (
        "You are advising a product analyst who is about to run AI story "
        "generation against this project's documentation. Assess the doc "
        "coverage and answer:\n"
        "1. Which doc types are strong / weak for story generation?\n"
        "2. What specific gaps would most improve generated stories?\n"
        "3. Which existing docs should be prioritised as context, beyond MASTER.md?\n\n"
        f"Doc inventory:\n{inventory}\n\n"
        "Return ONLY a valid JSON object (no markdown fences):\n"
        "{\n"
        '  "summary": "2-3 sentence assessment of overall coverage",\n'
        '  "strengths": ["short phrase", ...],\n'
        '  "gaps": ["doc_type — concrete description of what is missing", ...],\n'
        '  "recommendation": "1-2 sentence next-action suggestion"\n'
        "}\n"
        "Max 5 strengths, max 5 gaps. Same language as the doc titles."
    )

    coverage_path = proj.entry.cod_doc_dir / "context_coverage.json"
    try:
        raw = _call_lite_raw(prompt, cfg, max_tokens=1200).strip()
        if raw.startswith("```"):
            raw_lines = raw.splitlines()
            raw = "\n".join(raw_lines[1:-1] if raw_lines[-1].strip() == "```" else raw_lines[1:])
        data = json.loads(raw)
        coverage = {
            "summary": str(data.get("summary", "")),
            "strengths": [str(x) for x in data.get("strengths", [])][:5],
            "gaps": [str(x) for x in data.get("gaps", [])][:5],
            "recommendation": str(data.get("recommendation", "")),
            "generated_at": __import__("datetime")
            .datetime.now(__import__("datetime").UTC)
            .isoformat(),
        }
        coverage_path.parent.mkdir(parents=True, exist_ok=True)
        coverage_path.write_text(json.dumps(coverage, ensure_ascii=False, indent=2))
    except (AIBackendError, json.JSONDecodeError, Exception) as exc:
        coverage = {
            "summary": "",
            "strengths": [],
            "gaps": [],
            "recommendation": "",
            "generated_at": "",
            "error": str(exc),
        }

    return templates.TemplateResponse(
        request,
        "_frag/context_coverage.html",
        {"project": {"name": proj.entry.name}, "coverage": coverage},
    )


@router.post(
    "/p/{slug}/stories/section/{section_key}/analyze",
    response_class=HTMLResponse,
)
def stories_section_analyze(
    request: Request,
    slug: str,
    section_key: str,
    db: ProjectDb,
) -> Response:
    """Run AI summary for a single section and persist it.

    Returns an HTML fragment (just the summary block) so HTMX can swap it
    into place inside the section header without re-rendering the whole grid.
    """
    from cod_doc.services import section_summary_service as summaries_svc

    proj = get_project(slug)
    session, project_db_id = db
    cfg = get_config()
    summary_path = proj.entry.cod_doc_dir / "section_summaries.json"

    # Собрать истории секции ровно тем же правилом, что и список: сначала
    # хранимая секция (ADO-143), для непроставленных — вывод из прозы.
    # Раньше эти два места расходились: список писал сентинел "?", а здесь
    # сравнивалась сырая "" — из-за чего анализ никогда не совпадал.
    rows = stories.list_for_project(session, project_db_id)
    section_keys = stories.section_keys(session, project_db_id)
    section_stories: dict[str, str] = {}
    for s in rows:
        stored = section_keys.get(s.section_id) if s.section_id else None
        if stored is None:
            parsed = _parse_narrative(s.narrative)
            stored = _section_of(parsed.get("id_hint", "") or "") or NO_SECTION
        if stored == section_key:
            section_stories[s.story_id] = s.narrative

    if not section_stories:
        raise HTTPException(404, f"No stories in section {section_key}")

    try:
        dominant = summaries_svc.dominant_personas(
            session, project_id=project_db_id, story_ids=list(section_stories)
        )
        summary = summaries_svc.generate(
            summary_path, section_key, section_stories, cfg, dominant=dominant
        )
    except AIBackendError as exc:
        return templates.TemplateResponse(
            request,
            "_frag/section_summary.html",
            {
                "project": {"name": proj.entry.name},
                "section": section_key,
                "summary": None,
                "error": str(exc),
            },
        )

    return templates.TemplateResponse(
        request,
        "_frag/section_summary.html",
        {
            "project": {"name": proj.entry.name},
            "section": section_key,
            "summary": {
                "text": summary.text,
                "generated_at": summary.generated_at,
                "stale": False,
            },
            "error": "",
        },
    )


@router.post(
    "/p/{slug}/stories/{story_id}/status",
    response_class=HTMLResponse,
)
def story_update_status(
    request: Request,
    slug: str,
    story_id: str,
    db: ProjectDb,
    new_status: str = Form(...),
    reason: str = Form(""),
) -> Response:
    """Перевести историю в другое состояние; правила — ``story_status_machine``."""
    proj = get_project(slug)
    session, project_db_id = db
    story = stories.get(session, story_id, project_id=project_db_id)
    if story is None:
        raise HTTPException(404, f"Story не найдена: {story_id}")
    try:
        target = UserStoryStatus(new_status.strip().lower())
    except ValueError as exc:
        raise HTTPException(400, f"Unknown status: {new_status}") from exc
    try:
        stories.update_status(
            session,
            project_id=project_db_id,
            story_id=story_id,
            new_status=target,
            author="human:web",
            reason=reason.strip() or None,
        )
    except StoryStatusError as exc:
        raise HTTPException(409, str(exc)) from exc
    session.commit()
    return RedirectResponse(url=f"/p/{proj.entry.name}/stories/{story_id}", status_code=303)
