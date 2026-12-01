"""Детерминированные правила пробелов линз (RFC 37 §3.4, §14.2): без LLM, только чтение.

Правило — ``(id, severity, текст, refs)``: ``refs`` возвращает ``ref`` каждой находки
(пусто — правила нет, ``(None,)`` — одна находка без ``ref``). Идентификаторы стабильны:
они попадают в ``assist_message.payload.rule`` и в отчёт замера ASI-042…043.
Пороги стартовые, калибруются там же.

Правило «обязательный раздел типа» ждёт ADO-118 (у ``doc_type_guides`` нет машинного
перечня), «принятый ADR вне связей» и «число без ссылки» — в ``checks`` (ASI-078…080).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal

from sqlalchemy import select

from cod_doc.domain.entities import (
    Link,
    OpenQuestion,
    QuestionLinkKind,
    QuestionOption,
    QuestionStatus,
    Task,
    canonical_task_status,
)
from cod_doc.infra.models import DocumentModel, FindingModel, ProjectModel, SectionModel
from cod_doc.services import (
    link_service,
    projection_service,
    question_service,
    relation_service,
    task_service,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sqlalchemy.orm import Session

__all__ = [
    "MIN_CONTEXT_CHARS",
    "MIN_SECTION_CHARS",
    "RULE_IDS",
    "SECTION_MIN_CHARS",
    "STALE_DAYS",
    "Gap",
    "document_gaps",
    "find_section",
    "is_drifted",
    "question_gaps",
    "section_gaps",
    "task_closed",
    "task_gaps",
]

MIN_CONTEXT_CHARS: Final = 200
MIN_SECTION_CHARS: Final = 120
SECTION_MIN_CHARS: Final = 200  # линза section: порог тела секции-предмета
STALE_DAYS: Final = 30
_MIN_OPTIONS: Final = 2
#: Проверяемый критерий: пункт чеклиста, имя теста или число.
CHECKABLE: Final = re.compile(r"^\s*[-*]\s*\[[ xX]\]|\btest_\w+|\d", re.MULTILINE)
_CLOSED_TASK: Final = frozenset({"done", "cancelled"})
_CLOSED_QUESTION: Final = frozenset({QuestionStatus.RESOLVED.value, QuestionStatus.DROPPED.value})
_DRIFTED: Final = frozenset(
    {projection_service.DriftStatus.EDITED_IN_PLACE, projection_service.DriftStatus.CONFLICT}
)

Severity = Literal["info", "warn"]


@dataclass(frozen=True, slots=True)
class Gap:
    rule: str  # 'question.no_owner'
    text: str
    ref: str | None = None
    severity: Severity = "warn"


@dataclass(frozen=True, slots=True)
class _Rule[F]:
    id: str
    severity: Severity
    text: str
    refs: Callable[[F], Sequence[str | None]]


def _apply[F](rules: Sequence[_Rule[F]], facts: F) -> list[Gap]:
    return [Gap(r.id, r.text, ref, r.severity) for r in rules for ref in r.refs(facts)]


def _when(cond: bool) -> tuple[None, ...]:
    return (None,) if cond else ()


# --- question ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _QuestionFacts:
    q: OpenQuestion
    options: list[QuestionOption]
    about: int  # связей `about`
    broken: bool
    now: datetime


def _question_facts(session: Session, project_id: int, ref: str) -> _QuestionFacts:
    q = question_service.get(session, project_id, ref)
    assert q is not None and q.row_id is not None
    try:
        views = relation_service.relations(
            session, project_id=project_id, ref=f"question:{q.question_id}", include_derived=False
        )
    except relation_service.RelationError:
        views = []
    broken = any(v.resolved is False for v in views) or any(
        b.question_id == q.question_id
        for b in question_service.broken_links(session, project_id=project_id)
    )
    return _QuestionFacts(
        q=q,
        options=question_service.list_options(session, q.row_id),
        about=sum(v.type == "about" for v in views),
        broken=broken,
        now=datetime.now(UTC),
    )


def _stale(f: _QuestionFacts) -> bool:
    updated = f.q.last_updated
    if updated is None or f.q.status is not QuestionStatus.OPEN:
        return False
    if updated.tzinfo is None:  # SQLite отдаёт наивное время
        updated = updated.replace(tzinfo=UTC)
    return f.now - updated > timedelta(days=STALE_DAYS)


_QUESTION_RULES: Final[tuple[_Rule[_QuestionFacts], ...]] = (
    _Rule(
        "question.no_owner",
        "warn",
        "Не назначен владелец вопроса.",
        lambda f: _when(not f.q.owner),
    ),
    _Rule(
        "question.no_options",
        "warn",
        "Нет вариантов ответа.",
        lambda f: _when(not f.options),
    ),
    _Rule(
        "question.single_option",
        "warn",
        "Один вариант: выбирать не из чего.",
        lambda f: _when(len(f.options) == _MIN_OPTIONS - 1),
    ),
    _Rule(
        "question.option_without_body",
        "info",
        "У варианта нет описания.",
        lambda f: [str(o.position) for o in f.options if not (o.body or "").strip()],
    ),
    _Rule(
        "question.no_context",
        "info",
        f"Контекст пуст или короче {MIN_CONTEXT_CHARS} символов.",
        lambda f: _when(len((f.q.context or "").strip()) < MIN_CONTEXT_CHARS),
    ),
    _Rule(
        "question.no_links",
        "warn",
        "Нет ни одной связи «about»: непонятно, к чему вопрос.",
        lambda f: _when(f.about == 0),
    ),
    _Rule(
        "question.broken_links",
        "warn",
        "Есть битые связи.",
        lambda f: _when(f.broken),
    ),
    _Rule(
        "question.stale",
        "info",
        f"Открыт и не менялся дольше {STALE_DAYS} дней.",
        lambda f: _when(_stale(f)),
    ),
)


def question_gaps(session: Session, project_id: int, ref: str) -> list[Gap]:
    return _apply(_QUESTION_RULES, _question_facts(session, project_id, ref))


# --- document ----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _DocumentFacts:
    doc_key: str
    sections: list[tuple[str, str]]  # (anchor, body)
    open_findings: int
    drifted: bool


def is_drifted(session: Session, doc: DocumentModel) -> bool:
    project = session.get(ProjectModel, doc.project_id)
    if project is None:
        return False
    try:
        report = projection_service.detect_drift(
            session, doc.row_id, root_path=Path(project.root_path)
        )
    except ValueError, OSError:  # нет корня или небезопасный путь — судить не о чем
        return False
    return report.status in _DRIFTED


def _document_facts(session: Session, project_id: int, doc_key: str) -> _DocumentFacts:
    doc = session.scalars(
        select(DocumentModel).where(
            DocumentModel.project_id == project_id, DocumentModel.doc_key == doc_key
        )
    ).one()
    paths = {doc.path, projection_service.normalize_repo_path(doc.path)}
    findings = session.scalars(
        select(FindingModel.row_id).where(
            FindingModel.project_id == project_id,
            FindingModel.status == "open",
            FindingModel.path.in_(paths),
        )
    ).all()
    return _DocumentFacts(
        doc_key=doc_key,
        sections=[(s.anchor, s.body) for s in doc.sections],
        open_findings=len(findings),
        drifted=is_drifted(session, doc),
    )


_DOCUMENT_RULES: Final[tuple[_Rule[_DocumentFacts], ...]] = (
    _Rule(
        "document.short_section",
        "info",
        f"Секция короче {MIN_SECTION_CHARS} символов.",
        lambda f: [
            f"{f.doc_key}#{anchor}"
            for anchor, body in f.sections
            if len(body.strip()) < MIN_SECTION_CHARS
        ],
    ),
    _Rule(
        "document.open_findings",
        "warn",
        "На документ указывают открытые находки.",
        lambda f: _when(f.open_findings > 0),
    ),
    _Rule(
        "document.drift",
        "warn",
        "Файл и БД разошлись: правка на диске или конфликт.",
        lambda f: _when(f.drifted),
    ),
)


def document_gaps(session: Session, project_id: int, doc_key: str) -> list[Gap]:
    return _apply(_DOCUMENT_RULES, _document_facts(session, project_id, doc_key))


# --- section -----------------------------------------------------------------------------


def find_section(
    session: Session, project_id: int, ref: str
) -> tuple[DocumentModel, SectionModel, int] | None:
    """``doc_key#anchor`` → документ, секция и её индекс в ``doc.sections``; нет — ``None``."""
    doc_key, _, anchor = ref.partition("#")
    doc = session.scalars(
        select(DocumentModel).where(
            DocumentModel.project_id == project_id, DocumentModel.doc_key == doc_key
        )
    ).one_or_none()
    if doc is None:
        return None
    i = next((i for i, s in enumerate(doc.sections) if s.anchor == anchor), None)
    return None if i is None else (doc, doc.sections[i], i)


@dataclass(frozen=True, slots=True)
class _SectionFacts:
    body: str
    links: list[Link]


def _section_facts(session: Session, project_id: int, ref: str) -> _SectionFacts:
    found = find_section(session, project_id, ref)
    assert found is not None
    sec = found[1]
    return _SectionFacts(sec.body, link_service.list_for_section(session, sec.row_id))


_SECTION_RULES: Final[tuple[_Rule[_SectionFacts], ...]] = (
    _Rule(
        "section.too_short",
        "info",
        f"Секция короче {SECTION_MIN_CHARS} символов.",
        lambda f: _when(len(f.body.strip()) < SECTION_MIN_CHARS),
    ),
    _Rule(
        "section.no_outgoing_links",
        "info",
        "У секции нет ни одной ссылки.",
        lambda f: _when(not f.links),
    ),
    _Rule(
        "section.broken_links",
        "warn",
        "Битая ссылка.",
        lambda f: [link.raw for link in f.links if not link.resolved],
    ),
)


def section_gaps(session: Session, project_id: int, ref: str) -> list[Gap]:
    return _apply(_SECTION_RULES, _section_facts(session, project_id, ref))


# --- task --------------------------------------------------------------------------------


def task_closed(status: str) -> bool:
    return canonical_task_status(status) in _CLOSED_TASK


@dataclass(frozen=True, slots=True)
class _TaskFacts:
    task: Task
    questions: list[dict[str, object]]


def _task_facts(session: Session, project_id: int, task_id: str) -> _TaskFacts:
    task = task_service.get(session, task_id, project_id=project_id)
    assert task is not None
    questions = question_service.linked_questions(
        session, project_id, target_kind=QuestionLinkKind.TASK, target_ref=task_id
    )
    return _TaskFacts(task, questions)


_TASK_RULES: Final[tuple[_Rule[_TaskFacts], ...]] = (
    _Rule(
        "task.no_acceptance",
        "warn",
        "Нет критериев приёмки.",
        lambda f: _when(not (f.task.acceptance or "").strip()),
    ),
    _Rule(
        "task.acceptance_not_checkable",
        "warn",
        "Критерии приёмки не проверяемы: нет чеклиста, имени теста или числа.",
        lambda f: _when(
            bool((f.task.acceptance or "").strip())
            and CHECKABLE.search(f.task.acceptance or "") is None
        ),
    ),
    _Rule(
        "task.question_resolved",
        "info",
        "Связанный вопрос закрыт, а задача открыта: учесть ответ.",
        lambda f: [
            f"question:{q['question_id']}" for q in f.questions if q["status"] in _CLOSED_QUESTION
        ],
    ),
    _Rule(
        "task.blocked_without_reason",
        "warn",
        "Задача заблокирована, причина не указана.",
        lambda f: _when(
            canonical_task_status(f.task.status) == "blocked" and not f.task.blocked_reason
        ),
    ),
)


def task_gaps(session: Session, project_id: int, task_id: str) -> list[Gap]:
    facts = _task_facts(session, project_id, task_id)
    if task_closed(facts.task.status):
        return []  # закрытую задачу не дорабатывают (RFC 37 §14.3)
    return _apply(_TASK_RULES, facts)


RULE_IDS: Final[dict[str, tuple[str, ...]]] = {
    "question": tuple(r.id for r in _QUESTION_RULES),
    "document": tuple(r.id for r in _DOCUMENT_RULES),
    "section": tuple(r.id for r in _SECTION_RULES),
    "task": tuple(r.id for r in _TASK_RULES),
}
