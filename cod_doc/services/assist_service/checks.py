"""Режим check: детерминированные замечания линз (RFC 37 §10, §14.2; ASI-078).

Правила только читают: ``relation_service.verify`` пишет ``to_uid`` и не вызывается,
поиск — без ``ensure_index``. Текст замечания — ссылки и короткие коды, без цитат тел:
он уходит и в промпт (``loop._prompt_remarks`` гейтит ``ref`` и маскирует). Замечания идут в ленту сессии до первого вызова LLM
(``loop._prepare``), в находки не записываются. Правила ``plan`` и ``revision`` — ASI-079.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal

from sqlalchemy import select

from cod_doc.infra.models import DocumentModel
from cod_doc.services import (
    adr_service,
    comment_service,
    link_service,
    question_service,
    relation_service,
    search_service,
)
from cod_doc.services.doc_type_guides import section_outline

from .gaps import document_gaps

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from .lenses import Lens, TargetInfo

__all__ = [
    "CHECK_MAX_REMARKS",
    "NUMBER_REMARKS_MAX",
    "Remark",
    "document_checks",
    "question_checks",
    "run_checks",
]

#: Потолок замечаний хода; сверх — одна запись «ещё N».
CHECK_MAX_REMARKS: Final = 30
#: Правило о числах шумит на версиях и датах: не больше стольких замечаний на документ.
NUMBER_REMARKS_MAX: Final = 10
ADR_SEARCH_LIMIT: Final = 5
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

Severity = Literal["info", "warn", "error"]


@dataclass(frozen=True, slots=True)
class Remark:
    rule: str  # 'document.number_without_link'
    severity: Severity
    text: str
    ref: str | None = None  # грамматика RFC 39: 'section:guide#setup'
    cites: tuple[str, ...] = ()  # E<n>; у детерминированных — evidence пакета линзы


def run_checks(
    session: Session, project_id: int, lens: Lens, info: TargetInfo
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


def document_checks(session: Session, project_id: int, info: TargetInfo) -> list[Remark]:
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


def question_checks(session: Session, project_id: int, info: TargetInfo) -> list[Remark]:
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
