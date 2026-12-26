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

from sqlalchemy import or_, select

from cod_doc.domain.entities import (
    Link,
    OpenQuestion,
    Plan,
    QuestionLinkKind,
    QuestionOption,
    QuestionStatus,
    StoryAcceptance,
    Task,
    UserStory,
    canonical_task_status,
)
from cod_doc.domain.relations import RefKind
from cod_doc.infra.models import (
    ADRModel,
    DependencyModel,
    DocumentModel,
    FindingModel,
    ProjectModel,
    SectionModel,
    TaskModel,
)
from cod_doc.services import (
    adr_service,
    link_service,
    plan_service,
    projection_service,
    question_service,
    relation_service,
    story_service,
    task_service,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.question_service import QuestionHintPayload

__all__ = [
    "ADR_ALTERNATIVES",
    "ADR_CONSEQUENCES",
    "ADR_REVISIT",
    "MIN_CONTEXT_CHARS",
    "MIN_SECTION_CHARS",
    "PLAN_RULES",
    "RULE_IDS",
    "SECTION_MIN_CHARS",
    "STALE_DAYS",
    "AggRule",
    "Gap",
    "adr_gaps",
    "aggregate",
    "document_gaps",
    "find_section",
    "is_drifted",
    "plan_facts",
    "plan_gaps",
    "question_gaps",
    "section_gaps",
    "story_facts",
    "story_gaps",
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
#: Пробелы плана агрегированы: одна запись на правило, в тексте — первые идентификаторы.
PLAN_GAP_HEAD: Final = 5
#: Названия разделов ADR (начало заголовка, без учёта регистра): поле ADR или заголовок в теле.
ADR_ALTERNATIVES: Final = ("альтернативы", "рассмотренные варианты", "alternatives", "options")
ADR_CONSEQUENCES: Final = ("последствия", "consequences")
ADR_REVISIT: Final = ("критерии пересмотра", "критерий пересмотра", "когда пересмотреть", "revisit")
_MIN_ALTERNATIVES: Final = 2
_HEADING: Final = re.compile(r"^(#{1,6})\s+(.+?)\s*$", re.MULTILINE)
#: Альтернатива — пункт списка или подзаголовок внутри раздела.
_ALT_ITEM: Final = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+\S", re.MULTILINE)
_ALT_HEAD: Final = re.compile(r"^#{2,6}\s+\S", re.MULTILINE)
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


def _question_facts(session: Session, project_id: ProjectId, ref: str) -> _QuestionFacts:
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


def question_gaps(session: Session, project_id: ProjectId, ref: str) -> list[Gap]:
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


def _document_facts(session: Session, project_id: ProjectId, doc_key: str) -> _DocumentFacts:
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


def document_gaps(session: Session, project_id: ProjectId, doc_key: str) -> list[Gap]:
    return _apply(_DOCUMENT_RULES, _document_facts(session, project_id, doc_key))


# --- section -----------------------------------------------------------------------------


def find_section(
    session: Session, project_id: ProjectId, ref: str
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


def _section_facts(session: Session, project_id: ProjectId, ref: str) -> _SectionFacts:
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


def section_gaps(session: Session, project_id: ProjectId, ref: str) -> list[Gap]:
    return _apply(_SECTION_RULES, _section_facts(session, project_id, ref))


# --- task --------------------------------------------------------------------------------


def task_closed(status: str) -> bool:
    return canonical_task_status(status) in _CLOSED_TASK


@dataclass(frozen=True, slots=True)
class _TaskFacts:
    task: Task
    questions: list[QuestionHintPayload]
    open_blockers: list[str]


def _task_facts(session: Session, project_id: ProjectId, task_id: str) -> _TaskFacts:
    task = task_service.get(session, task_id, project_id=project_id)
    assert task is not None and task.row_id is not None
    questions = question_service.linked_questions(
        session, project_id, target_kind=QuestionLinkKind.TASK, target_ref=task_id
    )
    return _TaskFacts(task, questions, task_service.open_blockers(session, task.row_id))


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
            canonical_task_status(f.task.status) == "blocked"
            and not f.task.blocked_reason
            and not f.open_blockers
        ),
    ),
)


def task_gaps(session: Session, project_id: ProjectId, task_id: str) -> list[Gap]:
    facts = _task_facts(session, project_id, task_id)
    if task_closed(facts.task.status):
        return []  # закрытую задачу не дорабатывают (RFC 37 §14.3)
    return _apply(_TASK_RULES, facts)


# --- plan --------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PlanFacts:
    plan: Plan
    progress: plan_service.PlanProgress
    critical_path: list[str]
    cycles: list[list[str]]
    done_with_unfinished: list[str]
    open_tasks: list[tuple[str, str, str | None]]  # (task_id, title, acceptance) по task_id
    isolated: list[str]  # открытые без рёбер blocks и вне критического пути


def plan_facts(session: Session, project_id: ProjectId, scope: str) -> PlanFacts:
    plan = plan_service.get_by_scope(session, scope, project_id=project_id)
    assert plan is not None and plan.row_id is not None
    pid = plan.row_id
    cp = plan_service.critical_path(session, pid, project_id=project_id).task_ids
    report = plan_service.audit(session, pid, project_id=project_id)
    rows = session.execute(
        select(TaskModel.row_id, TaskModel.task_id, TaskModel.title, TaskModel.acceptance,
               TaskModel.status)
        .where(TaskModel.plan_id == pid, TaskModel.project_id == project_id)
        .order_by(TaskModel.task_id)
    ).all()  # fmt: skip
    open_rows = [r for r in rows if not task_closed(r.status)]
    ids = [r.row_id for r in open_rows]
    linked = {
        rid
        for edge in session.execute(
            select(DependencyModel.from_task_id, DependencyModel.to_task_id).where(
                DependencyModel.kind == "blocks",
                or_(DependencyModel.from_task_id.in_(ids), DependencyModel.to_task_id.in_(ids)),
            )
        )
        for rid in edge
    }
    return PlanFacts(
        plan=plan,
        progress=plan_service.recalc(session, pid, project_id=project_id),
        critical_path=cp,
        cycles=report.cycles,
        done_with_unfinished=report.done_with_unfinished_blocks,
        open_tasks=[(r.task_id, r.title, r.acceptance) for r in open_rows],
        isolated=[r.task_id for r in open_rows if r.row_id not in linked and r.task_id not in cp],
    )


#: Агрегированное правило: (правило, серьёзность, текст, находки: [(метка, ref)]).
type AggRule[F] = tuple[str, Severity, str, Callable[[F], list[tuple[str, str]]]]


def aggregate[F](rules: Sequence[AggRule[F]], facts: F) -> list[Gap]:
    """Одна запись на правило: число находок и первые метки; ref — первой находки."""
    out = []
    for rule, severity, text, find in rules:
        if hits := find(facts):
            head = ", ".join(label for label, _ in hits[:PLAN_GAP_HEAD])
            more = f" и ещё {len(hits) - PLAN_GAP_HEAD}" if len(hits) > PLAN_GAP_HEAD else ""
            out.append(Gap(rule, f"{text}: {len(hits)} — {head}{more}.", hits[0][1], severity))
    return out


PLAN_RULES: Final[tuple[AggRule[PlanFacts], ...]] = (
    (
        "plan.empty_section",
        "warn",
        "Секции без задач",
        lambda f: [
            (s.letter, f"plan_section:{f.plan.scope}#{s.letter}")
            for s in f.progress.sections
            if s.total == 0
        ],
    ),
    (
        "plan.task_without_acceptance",
        "warn",
        "Открытые задачи без критериев приёмки",
        lambda f: [(t, f"task:{t}") for t, _, acc in f.open_tasks if not (acc or "").strip()],
    ),
    (
        "plan.isolated_task",
        "info",
        "Открытые задачи без зависимостей вне критического пути",
        lambda f: [(t, f"task:{t}") for t in f.isolated],
    ),
    (
        "plan.cycle",
        "warn",
        "Циклы зависимостей",
        lambda f: [(" → ".join(c), f"task:{c[0]}") for c in f.cycles if c],
    ),
)


def plan_gaps(session: Session, project_id: ProjectId, scope: str) -> list[Gap]:
    return aggregate(PLAN_RULES, plan_facts(session, project_id, scope))


# --- story -------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class StoryFacts:
    story: UserStory
    coverage: story_service.StoryCoverage
    criteria: list[StoryAcceptance]
    tasks: list[Task]
    scenarios: dict[str, str | None]  # ref → заголовок: сценарии истории и её критериев
    unverified: list[int]  # позиции критериев без сценария


def _scenarios(session: Session, project_id: ProjectId, ref: str) -> dict[str, str | None]:
    try:
        views = relation_service.relations(
            session, project_id=project_id, ref=ref, include_derived=False
        )
    except relation_service.RelationError:
        return {}
    return {
        v.other_ref: v.other_title
        for v in views
        if v.other is not None and v.other.kind is RefKind.SCENARIO
    }


def story_facts(session: Session, project_id: ProjectId, story_id: str) -> StoryFacts:
    story = story_service.get(session, story_id, project_id=project_id)
    assert story is not None
    sid = story.story_id
    criteria = story_service.list_acceptance(session, sid, project_id=project_id)
    scenarios = _scenarios(session, project_id, f"story:{sid}")
    unverified = []
    for a in criteria:
        own = _scenarios(session, project_id, f"criterion:{sid}#{a.position}")
        scenarios |= own
        if not own:
            unverified.append(a.position)
    return StoryFacts(
        story=story,
        coverage=story_service.coverage(session, sid, project_id=project_id),
        criteria=criteria,
        tasks=story_service.list_tasks(session, sid, project_id=project_id),
        scenarios=scenarios,
        unverified=unverified,
    )


_STORY_RULES: Final[tuple[_Rule[StoryFacts], ...]] = (
    _Rule(
        "story.no_criteria",
        "warn",
        "Нет критериев приёмки.",
        lambda f: _when(f.coverage.acceptance_total == 0),
    ),
    _Rule(
        "story.coverage_incomplete",
        "warn",
        "Покрытие неполное: нет реализующих задач или выполнены не все критерии.",
        lambda f: _when(
            f.story.status.value != "draft"
            and (
                f.coverage.tasks_total == 0
                or f.coverage.acceptance_met < f.coverage.acceptance_total
            )
        ),
    ),
)
_STORY_AGG: Final[tuple[AggRule[StoryFacts], ...]] = (
    (
        "story.criterion_without_scenario",
        "info",
        "Критерии без сценария",
        lambda f: [(f"#{p}", f"criterion:{f.story.story_id}#{p}") for p in f.unverified],
    ),
)


def story_gaps(session: Session, project_id: ProjectId, story_id: str) -> list[Gap]:
    facts = story_facts(session, project_id, story_id)
    return _apply(_STORY_RULES, facts) + aggregate(_STORY_AGG, facts)


# --- adr ---------------------------------------------------------------------------------


def _adr_sections(adr: ADRModel) -> dict[str, str]:
    """Разделы ADR: поля alternatives/consequences и заголовки markdown любого поля."""
    out = {"alternatives": adr.alternatives or "", "consequences": adr.consequences or ""}
    for text in (adr.context or "", adr.decision or "", out["alternatives"], out["consequences"]):
        heads = list(_HEADING.finditer(text))
        for i, m in enumerate(heads):
            level = len(m.group(1))
            end = next((h.start() for h in heads[i + 1 :] if len(h.group(1)) <= level), len(text))
            name = m.group(2).lower()
            out[name] = f"{out.get(name, '')}\n{text[m.end() : end]}".strip()
    return out


def _adr_section(secs: dict[str, str], names: tuple[str, ...]) -> str:
    return "\n".join(body for name, body in secs.items() if name.startswith(names)).strip()


def _alternatives(secs: dict[str, str]) -> int:
    text = _adr_section(secs, ADR_ALTERNATIVES)
    return max(len(_ALT_ITEM.findall(text)), len(_ALT_HEAD.findall(text)))


_ADR_RULES: Final[tuple[_Rule[dict[str, str]], ...]] = (
    _Rule(
        "adr.few_alternatives",
        "warn",
        f"Альтернатив меньше {_MIN_ALTERNATIVES}: нет раздела или в нём один вариант.",
        lambda f: _when(_alternatives(f) < _MIN_ALTERNATIVES),
    ),
    _Rule(
        "adr.no_consequences",
        "warn",
        "Нет раздела последствий.",
        lambda f: _when(not _adr_section(f, ADR_CONSEQUENCES)),
    ),
    _Rule(
        "adr.no_revisit_criteria",
        "info",
        "Нет критериев пересмотра: когда решение стоит вернуть на обсуждение.",
        lambda f: _when(not _adr_section(f, ADR_REVISIT)),
    ),
)


def adr_gaps(session: Session, project_id: ProjectId, adr_id: str) -> list[Gap]:
    adr = adr_service.get(session, project_id, adr_id)
    assert adr is not None
    return _apply(_ADR_RULES, _adr_sections(adr))


RULE_IDS: Final[dict[str, tuple[str, ...]]] = {
    "question": tuple(r.id for r in _QUESTION_RULES),
    "document": tuple(r.id for r in _DOCUMENT_RULES),
    "section": tuple(r.id for r in _SECTION_RULES),
    "task": tuple(r.id for r in _TASK_RULES),
    "plan": tuple(r[0] for r in PLAN_RULES),
    "story": tuple(r.id for r in _STORY_RULES) + tuple(r[0] for r in _STORY_AGG),
    "adr": tuple(r.id for r in _ADR_RULES),
    "finding": (),  # правил нет: находка сама — пробел
    "curator_item": (),
    "revision": (),
    "project": (),
}
