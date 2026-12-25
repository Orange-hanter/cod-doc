"""Режим check: детерминированные замечания линз (RFC 37 §10, §14.2; ASI-078).

Правила только читают: ``relation_service.verify`` пишет ``to_uid`` и не вызывается,
поиск — без ``ensure_index``. Текст замечания — ссылки и короткие коды, без цитат тел:
он уходит и в промпт (``loop._prompt_remarks`` гейтит ``ref`` и каждый источник из
``sources`` и маскирует). Замечания идут в ленту сессии до первого вызова LLM
(``loop._prepare``), в находки не записываются. Правила ``plan``, ``revision``, ``adr`` и
``section`` — ASI-079: каждое правило линзы — своя функция, линза собирает их кортежем.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from sqlalchemy import select

from cod_doc.domain.entities import EntityKind
from cod_doc.infra.models import DocumentModel
from cod_doc.services import (
    adr_service,
    comment_service,
    link_service,
    question_service,
    relation_service,
    revision_service,
    search_service,
)
from cod_doc.services.doc_type_guides import section_outline

from .gaps import (
    PLAN_RULES,
    AggRule,
    PlanFacts,
    aggregate,
    document_gaps,
    find_section,
    plan_facts,
)
from .lens_context import revision_owner, touched_anchors

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

    from .lenses import Lens, TargetInfo

__all__ = [
    "CHECK_MAX_REMARKS",
    "NUMBER_REMARKS_MAX",
    "REVISION_LINKS_HEAD",
    "SECTION_SHRINK_RATIO",
    "Remark",
    "adr_checks",
    "document_checks",
    "plan_checks",
    "question_checks",
    "revision_checks",
    "run_checks",
    "section_checks",
]

#: Потолок замечаний хода; сверх — одна запись «ещё N».
CHECK_MAX_REMARKS: Final = 30
#: Правило о числах шумит на версиях и датах: не больше стольких замечаний на документ.
NUMBER_REMARKS_MAX: Final = 10
ADR_SEARCH_LIMIT: Final = 5
#: Замечание о якоре перечисляет столько ссылающихся секций, остальные — числом.
REVISION_LINKS_HEAD: Final = 5
#: Секция «сократилась», если последняя правка убрала больше этой доли строк тела.
SECTION_SHRINK_RATIO: Final = 0.5
_RETIRED: Final = frozenset({"deprecated", "superseded"})
_ADR_EDGES: Final = ("amends", "depends_on", "supersedes")
_NOT_READY: Final = frozenset({"draft", "review"})
_FENCE_MIN: Final = 3
#: Абзац длиннее разбирается регэкспами только началом: стоимость линейна по телу.
_PARA_MAX: Final = 2000
_LINK: Final = re.compile(r"\[[^\]]+\]\([^)]+\)|\[\[[^\]]+\]\]")
#: Не числа-утверждения: даты и версии.
_NOT_FIGURE: Final = re.compile(r"\d{4}-\d{2}-\d{2}|v?\d+\.\d+(?:\.\d+)?(?!\s?%)")
_FIGURE: Final = re.compile(
    r"(?<![\w.])\d+(?:[.,]\d+)?\s?(?:%|‰|[$€₽]|(?:мс|ms|сек|с|s|мин|min|ч|h|час\w*|дн\w*|"
    r"раз\w*|тыс\w*|млн|млрд|руб\w*|[кКмМгГтТ][бБ]|[KMGT]i?B|rps|qps|RPS|QPS|x|×)(?!\w))"
)
#: Заголовок ханка: число строк «было» и «стало» (нет числа — одна строка).
_HUNK: Final = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")

Severity = Literal["info", "warn", "error"]


@dataclass(frozen=True, slots=True)
class Remark:
    rule: str  # 'document.number_without_link'
    severity: Severity
    text: str
    ref: str | None = None  # грамматика RFC 39: 'section:guide#setup'
    cites: tuple[str, ...] = ()  # E<n>; у детерминированных — evidence пакета линзы
    #: Прочие источники, названные в тексте: закрытый от LLM — и замечание не идёт в промпт.
    sources: tuple[str, ...] = ()


def run_checks(
    session: Session, project_id: ProjectId, lens: Lens, info: TargetInfo
) -> tuple[Remark, ...]:
    found = lens.checks(session, project_id, info)
    if len(found) <= CHECK_MAX_REMARKS:
        return tuple(found)
    rest = len(found) - CHECK_MAX_REMARKS
    more = Remark("checks.more", "info", f"ещё {rest} замечаний сверх потолка {CHECK_MAX_REMARKS}")
    return (*found[:CHECK_MAX_REMARKS], more)


# --- document ----------------------------------------------------------------------------


def _paragraphs(body: str) -> list[str]:
    """Абзацы вне блоков кода, построчно и линейно; незакрытый блок тянется до конца тела.

    Блок закрывает строка из того же символа (`` ` `` или ``~``) не короче открывающей.
    """
    paras: list[str] = []
    cur: list[str] = []
    fence: tuple[str, int] | None = None
    for line in body.splitlines():
        s = line.lstrip()
        ch = s[:1]
        run = len(s) - len(s.lstrip(ch)) if ch in ("`", "~") else 0
        if fence is not None:
            if ch == fence[0] and run >= fence[1]:
                fence = None
        elif run >= _FENCE_MIN:
            fence = (ch, run)
        elif s:
            cur.append(line)
            continue
        if cur:
            paras.append("\n".join(cur))
            cur = []
    if cur:
        paras.append("\n".join(cur))
    return paras


def _figures(doc_key: str, anchor: str, body: str) -> list[Remark]:
    """Абзацы с числом и единицей (или процентом) без ссылки в том же абзаце."""
    out = []
    for whole in _paragraphs(body):
        para = whole[:_PARA_MAX]
        if _LINK.search(para):
            continue
        if (m := _FIGURE.search(_NOT_FIGURE.sub(" ", para))) is not None:
            out.append(
                Remark(
                    "document.number_without_link",
                    "info",
                    f"Число «{m.group(0).strip()}» без ссылки на источник в том же абзаце.",
                    f"section:{doc_key}#{anchor}",
                )
            )
    return out


def document_checks(session: Session, project_id: ProjectId, info: TargetInfo) -> list[Remark]:
    doc = session.scalars(
        select(DocumentModel).where(
            DocumentModel.project_id == project_id, DocumentModel.doc_key == info.ref
        )
    ).one()
    key, ref = doc.doc_key, f"document:{doc.doc_key}"
    secs = list(doc.sections)
    broken = [
        (s.anchor, link.raw)
        for s in secs
        for link in link_service.list_for_section(session, s.row_id)
        if link.resolved is False
    ]
    comments = comment_service.list_for_document(
        session, doc.row_id, project_id=project_id, include_resolved=False
    )
    # дрейф и находки — те же вызовы, что у карточки пробелов линзы document
    gaps = {g.rule: g for g in document_gaps(session, project_id, key)}
    out: list[Remark] = []
    if doc.status in _NOT_READY:
        why = [f"пустая секция {s.anchor}" for s in secs if not s.body.strip()]
        why += [f"битые ссылки: {len(broken)}"] if broken else []
        why += [f"открытые комментарии: {len(comments)}"] if comments else []
        why += ["файл и БД разошлись"] if "document.drift" in gaps else []
        if why:
            text = f"Документ в статусе {doc.status} не готов к принятию:\n" + "\n".join(
                f"- {w}" for w in why
            )
            out.append(Remark("document.draft_not_ready", "warn", text, ref))
    outline = section_outline(doc.type)
    level2 = sum(s.level == 2 for s in secs)  # noqa: PLR2004 — уровень заголовка, не порог
    if level2 < len(outline):
        out.append(
            Remark(
                "document.fewer_sections_than_type",
                "info",
                f"Секций второго уровня {level2}, в перечне разделов типа {doc.type} — "
                f"{len(outline)}: {', '.join(outline)}.",
                ref,
            )
        )
    out += [r for s in secs for r in _figures(key, s.anchor, s.body)][:NUMBER_REMARKS_MAX]
    out += [
        Remark("document.broken_links", "warn", f"Битая ссылка: {raw}", f"section:{key}#{anchor}")
        for anchor, raw in broken
    ]
    out += [
        Remark(rule, "warn", g.text, ref)
        for rule in ("document.drift", "document.open_findings")
        if (g := gaps.get(rule)) is not None
    ]
    return out


# --- question ----------------------------------------------------------------------------


def question_checks(session: Session, project_id: ProjectId, info: TargetInfo) -> list[Remark]:
    q = question_service.get(session, project_id, info.ref)
    assert q is not None and q.row_id is not None
    ref = f"question:{q.question_id}"
    try:
        views = relation_service.relations(
            session, project_id=project_id, ref=ref, include_derived=False
        )
    except relation_service.RelationError:
        views = []
    out = [
        Remark(
            "question.broken_relations",
            "warn",
            f"Связь «{v.label}» ведёт в {v.other_ref}: цель не найдена.",
            ref,
        )
        for v in views
        if not v.resolved
    ]
    out += [
        Remark(
            "question.option_without_body",
            "info",
            f"У варианта {o.position} «{o.title}» нет описания.",
            ref,
        )
        for o in question_service.list_options(session, q.row_id)
        if not (o.body or "").strip()
    ]
    linked = {v.other_ref for v in views}
    try:
        hits = search_service.search(
            session, project_id=project_id, query=q.title, scope="adr", limit=ADR_SEARCH_LIMIT
        )["by_kind"].get("adr", [])
    except search_service.SearchIndexMissing:
        hits = []
    for h in hits:
        adr = adr_service.get(session, project_id, h["ref"])
        if adr is not None and adr.status == "accepted" and f"adr:{adr.adr_id}" not in linked:
            out.append(
                Remark(
                    "question.accepted_adr_not_linked",
                    "info",
                    f"Принятый {adr.adr_id} «{adr.title}» похож на вопрос и не связан с ним.",
                    f"adr:{adr.adr_id}",
                )
            )
    return out


# --- plan --------------------------------------------------------------------------------

#: Правила пробелов плана (те же факты и тексты) плюс дрейф аудита; цикл — ошибка.
_PLAN_CHECKS: Final[tuple[AggRule[PlanFacts], ...]] = (
    *PLAN_RULES,
    (
        "plan.done_with_open_blockers",
        "warn",
        "Выполненные задачи с незакрытыми блокерами",
        lambda f: [(t, f"task:{t}") for t in f.done_with_unfinished],
    ),
)
_PLAN_SEVERITY: Final[dict[str, Severity]] = {"plan.cycle": "error"}


def plan_checks(session: Session, project_id: ProjectId, info: TargetInfo) -> list[Remark]:
    """Одно замечание на правило; в ``sources`` — все найденные объекты, не только первые."""
    facts = plan_facts(session, project_id, info.ref)
    out = []
    for rule in _PLAN_CHECKS:
        for g in aggregate((rule,), facts):
            sources = tuple(ref for _, ref in rule[3](facts))
            severity = _PLAN_SEVERITY.get(g.rule, g.severity)
            out.append(Remark(g.rule, severity, g.text, g.ref, sources=sources))
    return out


# --- revision ----------------------------------------------------------------------------


def _deletes_section(diff: str) -> bool:
    if diff.lstrip()[:1] != "{":
        return False
    try:
        data = json.loads(diff)
    except ValueError:
        return False
    return isinstance(data, dict) and data.get("op") == "delete_section"


def _referenced_anchor(session: Session, project_id: ProjectId, info: TargetInfo) -> list[Remark]:
    """Ревизия задела якорь, на который ссылаются секции других документов."""
    rev = revision_service.get(session, info.ref, project_id=project_id)
    owner = revision_owner(session, project_id, rev) if rev is not None else None
    if rev is None or owner is None or owner.partition(":")[0] not in {"document", "section"}:
        return []
    key = owner.partition(":")[2].split("#", 1)[0]
    anchors = touched_anchors(owner, rev.diff)
    if not anchors:
        return []
    incoming = link_service.list_incoming_for_doc(session, project_id, key)
    severity: Severity = "error" if _deletes_section(rev.diff) else "warn"
    what = "удалена" if severity == "error" else "изменена"
    out = []
    for anchor in anchors:
        refs = list(
            dict.fromkeys(
                f"{il.source_doc_key}#{il.section_anchor}"
                for il in incoming
                if il.target_anchor == anchor
            )
        )
        if not refs:
            continue
        head = ", ".join(refs[:REVISION_LINKS_HEAD])
        rest = len(refs) - REVISION_LINKS_HEAD
        more = f" и ещё {rest}" if rest > 0 else ""
        out.append(
            Remark(
                "revision.referenced_anchor_changed",
                severity,
                f"Секция {key}#{anchor} {what}, на её якорь ссылаются: {head}{more}.",
                owner,
                sources=tuple(f"section:{r}" for r in refs),
            )
        )
    return out


def revision_checks(session: Session, project_id: ProjectId, info: TargetInfo) -> list[Remark]:
    return _referenced_anchor(session, project_id, info)


# --- adr ---------------------------------------------------------------------------------

type _Near = list[tuple[relation_service.RelationView, str | None]]


def _adr_neighbours(session: Session, project_id: ProjectId, ref: str) -> _Near:
    """Соседи по связям ``adr_graph`` со статусом; ``None`` — сосед не найден."""
    try:
        views = relation_service.relations(
            session, project_id=project_id, ref=ref, types=_ADR_EDGES, include_derived=False
        )
    except relation_service.RelationError:
        return []
    out: _Near = []
    for v in views:
        other = adr_service.get(session, project_id, v.other_ref.partition(":")[2])
        out.append((v, other.status if other is not None else None))
    return out


def _depends_on_retired(
    session: Session, project_id: ProjectId, ref: str, near: _Near
) -> list[Remark]:
    """Связь «уточняет/опирается» на отменённый или заменённый ADR без связи на замену."""
    linked = {v.other_ref for v, _ in near}
    out = []
    for v, status in near:
        if v.direction != "out" or v.type == "supersedes" or status not in _RETIRED:
            continue
        repl = [
            r.other_ref
            for r, _ in _adr_neighbours(session, project_id, v.other_ref)
            if r.type == "supersedes" and r.direction == "in"
        ]
        if any(r in linked for r in repl):
            continue
        by = f"заменён {', '.join(repl)}, связи с заменой нет" if repl else "замены нет"
        out.append(
            Remark(
                "adr.depends_on_retired",
                "warn",
                f"{ref} {v.label} {v.other_ref} ({status}): {by}.",
                v.other_ref,
                sources=tuple(repl),
            )
        )
    return out


def _conflicting_neighbours(ref: str, near: _Near) -> list[Remark]:
    """Связь замены между двумя принятыми ADR: одно из решений должно было уйти."""
    return [
        Remark(
            "adr.conflicting_neighbours",
            "warn",
            f"{ref} и {v.other_ref} оба accepted, хотя связаны заменой ({v.label}).",
            v.other_ref,
        )
        for v, status in near
        if v.type == "supersedes" and status == "accepted"
    ]


def adr_checks(session: Session, project_id: ProjectId, info: TargetInfo) -> list[Remark]:
    if info.state != "accepted":
        return []
    ref = f"adr:{info.ref}"
    near = _adr_neighbours(session, project_id, ref)
    return _depends_on_retired(session, project_id, ref, near) + _conflicting_neighbours(ref, near)


# --- section -----------------------------------------------------------------------------


def _lines_lost(diff: str) -> int:
    """Сколько строк убрал unified diff: сумма (было − стало) по заголовкам ханков.

    Строки диффа не разбираются: ``_unified_diff`` пишет с ``lineterm=""``, и заголовки
    файлов и последняя строка без перевода склеены с соседними.
    """
    return sum(int(old or 1) - int(new or 1) for old, new in _HUNK.findall(diff))


def _shrunk(session: Session, project_id: ProjectId, info: TargetInfo) -> list[Remark]:
    """Последняя правка секции убрала больше ``SECTION_SHRINK_RATIO`` строк тела."""
    found = find_section(session, project_id, info.ref)
    if found is None:
        return []
    sec = found[1]
    revs = revision_service.list_for_entity(
        session, EntityKind.SECTION, sec.row_id, limit=2, project_id=project_id
    )
    if len(revs) < 2:  # noqa: PLR2004 — первая ревизия: сравнивать не с чем
        return []
    lost = _lines_lost(revs[-1].diff)
    before = len(sec.body.splitlines()) + lost
    if before <= 0 or lost / before <= SECTION_SHRINK_RATIO:
        return []
    return [
        Remark(
            "section.shrunk",
            "info",
            f"Последняя правка сократила секцию на {round(100 * lost / before)}% строк "
            f"(было {before}, стало {before - lost}).",
            f"section:{info.ref}",
        )
    ]


def section_checks(session: Session, project_id: ProjectId, info: TargetInfo) -> list[Remark]:
    return _shrunk(session, project_id, info)
