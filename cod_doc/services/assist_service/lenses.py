"""Линзы ассистента (RFC 37 §14.1): вид предмета, правила пробелов, read-тулы и операции.

Фаза B — линзы ``question`` и ``document``, раздел F — ``section`` и следующие. Модуль не
импортирует ``curator_ops``; согласованность операций проверяет гейт
``test_assist_lens_registry.py``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Literal, Protocol
from urllib.parse import parse_qsl, urlencode

from sqlalchemy import select

from cod_doc.domain.entities import (
    AssistMode,
    AssistTargetKind,
    EntityKind,
    canonical_task_status,
)
from cod_doc.infra.models import (
    DocumentModel,
    FindingModel,
    OpenQuestionModel,
    PlanModel,
    ProjectModel,
    TaskModel,
    UserStoryModel,
)
from cod_doc.services import (
    adr_service,
    finding_service,
    llm_privacy,
    plan_service,
    question_service,
    revision_service,
    story_service,
    task_service,
)

from . import curator_items, lens_context
from .checks import (
    Remark,
    adr_checks,
    document_checks,
    plan_checks,
    question_checks,
    revision_checks,
    section_checks,
)
from .errors import AssistTargetError
from .gaps import (
    Gap,
    adr_gaps,
    document_gaps,
    find_section,
    plan_gaps,
    question_gaps,
    section_gaps,
    story_gaps,
    task_closed,
    task_gaps,
)
from .lens_context import ContextBudget, ContextItem, PacketResult

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.entities import ContextChip
    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.llm_privacy import PrivacyPolicy

__all__ = [
    "FILTER_VALUE_MAX_CHARS",
    "LENSES",
    "READ_TOOL_NAMES",
    "SELECTION_MAX_CHARS",
    "ContextBudget",
    "ContextItem",
    "Gap",
    "GapCard",
    "Lens",
    "QuickAction",
    "TargetInfo",
    "TargetRef",
    "has_checks",
    "lens_for",
    "ops_for",
    "resolve_target",
]

SELECTION_MAX_CHARS: Final = 2000
#: Фильтры экрана — строка запроса страницы (``status=blocked&section=F``), ASI-076.
FILTERS_MAX_CHARS: Final = 500
FILTER_VALUE_MAX_CHARS: Final = 100
#: Ключи строки запроса, которые читает страница экрана (параметры её обработчика без
#: служебных error/notice/limit/offset); прочие ключи и экраны без фильтров — отбрасываются.
SCREEN_FILTERS: Final[Mapping[str, frozenset[str]]] = {
    "tasks_list": frozenset({"plan", "status", "view", "closed"}),
    "tasks_legacy_list": frozenset({"status"}),
    "docs_list": frozenset({"q", "type", "status", "node", "group", "view"}),
    "docs_import": frozenset({"doc_key", "type"}),
    "questions_list": frozenset({"status", "priority", "owner"}),
    "stories_list": frozenset({"group_by"}),
    "roadmap_page": frozenset({"history", "backlog"}),
    "adr_list": frozenset({"status", "view"}),
    "scenarios_list": frozenset({"kind", "group", "status"}),
    "search_page": frozenset({"q", "scope"}),
    "proposals_list": frozenset({"source"}),
    "metrics_dashboard": frozenset({"days"}),
    "revisions_log": frozenset({"entity_kind", "entity_id"}),
    "activity_feed": frozenset({"who"}),
    "assist_list": frozenset({"kind", "ref", "status"}),
}


def _clean_filters(screen: str | None, raw: str) -> str | None:
    """Строка запроса страницы → только ключи экрана, значения не длиннее потолка."""
    keys = SCREEN_FILTERS.get(screen or "", frozenset())
    pairs = [
        (k, v[:FILTER_VALUE_MAX_CHARS])
        for k, v in parse_qsl(raw[:FILTERS_MAX_CHARS])
        if k in keys
    ] if keys else []  # fmt: skip
    return urlencode(pairs) or None


def _cut_selection(text: str) -> str:
    """Начало выделения. Политики проекта здесь нет: встроенные маски и обрезка по слову,
    чтобы от секрета, который узнаёт только своя маска, не осталось начала.
    """
    masked = llm_privacy.mask(llm_privacy.load_policy(None), text).text
    if len(masked) <= SELECTION_MAX_CHARS:  # маска короче секрета: резать уже нечего
        return masked
    return llm_privacy.cut_words(masked, SELECTION_MAX_CHARS - 1) + "…"


#: Имя экрана — имя обработчика маршрута; иное (ввод пользователя) отбрасывается.
_SCREEN: Final = re.compile(r"[a-z][a-z0-9_]{0,63}")
#: Read-тулы ассистента, RFC 37 §13.4. Сверка с реестром ``read_tools.py`` — ASI-018.
READ_TOOL_NAMES: Final = (
    "context_get",
    "ctx_search",
    "doc_get",
    "doc_section_get",
    "question_get",
    "adr_get",
    "task_get",
    "story_get",
    "finding_get",
    "relations",
    "revision_get",
    "revision_list",
    "activity_list",
    "structure_context",
    "code_excerpt",
)


@dataclass(frozen=True, slots=True)
class TargetRef:
    kind: str
    ref: str = ""
    screen: str | None = None
    selection: str | None = None  # длиннее SELECTION_MAX_CHARS обрезается с '…'
    anchor: str | None = None
    filters: str | None = None  # длиннее FILTERS_MAX_CHARS обрезается

    def __post_init__(self) -> None:
        sel = self.selection
        if sel is not None and len(sel) > SELECTION_MAX_CHARS:
            object.__setattr__(self, "selection", _cut_selection(sel))
        if self.screen is not None and not _SCREEN.fullmatch(self.screen):
            object.__setattr__(self, "screen", None)
        if self.filters is not None:
            object.__setattr__(self, "filters", _clean_filters(self.screen, self.filters))

    @classmethod
    def parse(cls, text: str) -> TargetRef:
        """``question:Q-012``, ``document:adr/ADR-001``, ``section:key#anchor``, ``project``."""
        kind, _, ref = text.partition(":")
        try:
            AssistTargetKind(kind)
        except ValueError:
            raise AssistTargetError(kind, ref, "неизвестный вид предмета") from None
        if kind == AssistTargetKind.SECTION:
            ref, _, anchor = ref.partition("#")
            return cls(kind, ref, anchor=anchor or None)
        return cls(kind, ref)


@dataclass(frozen=True, slots=True)
class GapCard:
    target: TargetRef
    lens: str
    gaps: tuple[Gap, ...]


@dataclass(frozen=True, slots=True)
class TargetInfo:
    kind: str
    ref: str
    uid: str | None
    title: str
    head_revision: str | None
    graph_ref: str | None  # ref в грамматике RFC 39; None у project/curator_item
    state: str | None = None  # состояние предмета для Lens.ops_filter (RFC 37 §22, ASI-070)
    #: Источники предмета помимо graph_ref, каждый проверяется на приватность: файл
    #: находки, предмет и цель ссылки пункта очереди куратора (ASI-072).
    privacy_refs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class QuickAction:
    name: str  # 'propose_answer'
    label: str  # «Предложить ответ»
    mode: AssistMode
    text: str  # реплика по умолчанию
    op: str | None = None  # операция, которую действие предлагает (ASI-065…076)


class _Context(Protocol):
    """Пакет контекста хода (ASI-017); ``utterance`` — реплика хода (нужна линзе project)."""

    def __call__(
        self,
        s: Session,
        p: ProjectId,
        info: TargetInfo,
        target: TargetRef,
        chips: Sequence[ContextChip],
        policy: PrivacyPolicy,
        budget: ContextBudget,
        /,
        *,
        utterance: str | None = None,
    ) -> PacketResult: ...


@dataclass(frozen=True, slots=True)
class Lens:
    name: str
    target_kind: AssistTargetKind
    resolve: Callable[[Session, ProjectId, TargetRef], TargetInfo]
    #: Пакет контекста хода (ASI-017): предмет, чипы сессии, политика приватности, бюджет.
    context: _Context
    gaps: Callable[[Session, ProjectId, TargetInfo], list[Gap]]
    #: Детерминированные замечания режима check (ASI-078); у линз без правил — пусто.
    checks: Callable[[Session, ProjectId, TargetInfo], list[Remark]]
    ops: Mapping[str, tuple[str, ...]]  # ключ — значение AssistMode
    read_tools: tuple[str, ...]
    turn_access: Literal["writer", "question"]
    actions: tuple[QuickAction, ...]
    prompt: str  # 'lenses/question.md'
    #: Сужает операции по состоянию предмета (``adr_update`` только у ``proposed``).
    ops_filter: Callable[[TargetInfo, tuple[str, ...]], tuple[str, ...]] | None = None


# --- question ----------------------------------------------------------------------------


def _resolve_question(session: Session, project_id: ProjectId, target: TargetRef) -> TargetInfo:
    q = question_service.get(session, project_id, target.ref)
    if q is None or q.row_id is None:
        raise AssistTargetError(target.kind, target.ref)
    uid = session.scalars(
        select(OpenQuestionModel.uid).where(OpenQuestionModel.row_id == q.row_id)
    ).one()
    return TargetInfo(
        kind="question",
        ref=q.question_id,
        uid=uid,
        title=q.title,
        head_revision=revision_service.head_for_entity(
            session, EntityKind.QUESTION, q.row_id, project_id=project_id
        ),
        graph_ref=f"question:{q.question_id}",
        state=q.status.value,
    )


# --- document ----------------------------------------------------------------------------


def _resolve_document(session: Session, project_id: ProjectId, target: TargetRef) -> TargetInfo:
    doc = session.scalars(
        select(DocumentModel).where(
            DocumentModel.project_id == project_id, DocumentModel.doc_key == target.ref
        )
    ).one_or_none()
    if doc is None:
        raise AssistTargetError(target.kind, target.ref)
    return TargetInfo(
        kind="document",
        ref=doc.doc_key,
        uid=doc.uid,
        title=doc.title,
        head_revision=revision_service.head_for_entity(
            session, EntityKind.DOCUMENT, doc.row_id, project_id=project_id
        ),
        graph_ref=f"document:{doc.doc_key}",
        state=doc.status,
    )


# --- section -----------------------------------------------------------------------------


def _resolve_section(session: Session, project_id: ProjectId, target: TargetRef) -> TargetInfo:
    # ``TargetRef.parse('section:key#a')`` отдаёт якорь отдельно, веб и MCP — в ref
    ref = target.ref if "#" in target.ref else f"{target.ref}#{target.anchor or ''}"
    found = find_section(session, project_id, ref)
    if found is None:
        raise AssistTargetError(target.kind, ref)
    doc, sec, _ = found
    ref = f"{doc.doc_key}#{sec.anchor}"
    return TargetInfo(
        kind="section",
        ref=ref,
        uid=sec.uid,
        title=sec.heading,
        head_revision=revision_service.head_for_entity(
            session, EntityKind.SECTION, sec.row_id, project_id=project_id
        ),
        graph_ref=f"section:{ref}",
    )


# --- task --------------------------------------------------------------------------------


def _resolve_task(session: Session, project_id: ProjectId, target: TargetRef) -> TargetInfo:
    task = task_service.get(session, target.ref, project_id=project_id)
    if task is None or task.row_id is None or task.task_id is None:
        raise AssistTargetError(target.kind, target.ref)
    uid = session.scalars(select(TaskModel.uid).where(TaskModel.row_id == task.row_id)).one()
    return TargetInfo(
        kind="task",
        ref=task.task_id,
        uid=uid,
        title=task.title,
        head_revision=revision_service.head_for_entity(
            session, EntityKind.TASK, task.row_id, project_id=project_id
        ),
        graph_ref=f"task:{task.task_id}",
        state=canonical_task_status(task.status),
    )


def _open_task_ops(info: TargetInfo, ops: tuple[str, ...]) -> tuple[str, ...]:
    """Закрытую задачу ассистент не правит: ни операций, ни быстрых действий generate."""
    return () if info.state is not None and task_closed(info.state) else ops


# --- plan --------------------------------------------------------------------------------


def _resolve_plan(session: Session, project_id: ProjectId, target: TargetRef) -> TargetInfo:
    # ref — scope: row_id не совпадает на репликах и не читается человеком (RFC 37 §22)
    plan = plan_service.get_by_scope(session, target.ref, project_id=project_id)
    if plan is None or plan.row_id is None:
        raise AssistTargetError(target.kind, target.ref)
    uid = session.scalars(select(PlanModel.uid).where(PlanModel.row_id == plan.row_id)).one()
    return TargetInfo(
        kind="plan",
        ref=plan.scope,
        uid=uid,
        title=plan.scope,
        head_revision=revision_service.head_for_entity(
            session, EntityKind.PLAN, plan.row_id, project_id=project_id
        ),
        graph_ref=f"plan:{plan.scope}",
    )


# --- story -------------------------------------------------------------------------------


def _resolve_story(session: Session, project_id: ProjectId, target: TargetRef) -> TargetInfo:
    story = story_service.get(session, target.ref, project_id=project_id)
    if story is None or story.row_id is None:
        raise AssistTargetError(target.kind, target.ref)
    uid = session.scalars(
        select(UserStoryModel.uid).where(UserStoryModel.row_id == story.row_id)
    ).one()
    persona = story_service.role_labels(session, project_id=project_id, stories=[story])[
        story.story_id
    ]["persona"]
    return TargetInfo(
        kind="story",
        ref=story.story_id,
        uid=uid,
        title=f"{persona}: {story.narrative}",
        head_revision=revision_service.head_for_entity(
            session, EntityKind.STORY, story.row_id, project_id=project_id
        ),
        graph_ref=f"story:{story.story_id}",
        state=story.status.value,
    )


# --- adr ---------------------------------------------------------------------------------


def _resolve_adr(session: Session, project_id: ProjectId, target: TargetRef) -> TargetInfo:
    adr = adr_service.get(session, project_id, target.ref)
    if adr is None:
        raise AssistTargetError(target.kind, target.ref)
    return TargetInfo(
        kind="adr",
        ref=adr.adr_id,
        uid=adr.uid,
        title=adr.title,
        head_revision=revision_service.head_for_entity(
            session, EntityKind.ADR, adr.row_id, project_id=project_id
        ),
        graph_ref=f"adr:{adr.adr_id}",
        state=adr.status,
    )


def _proposed_adr_ops(info: TargetInfo, ops: tuple[str, ...]) -> tuple[str, ...]:
    """Принятый, отменённый или заменённый ADR не правят: новый ADR — через вопрос."""
    return ops if info.state == "proposed" else tuple(op for op in ops if op != "adr_update")


# --- finding -----------------------------------------------------------------------------


def _resolve_finding(session: Session, project_id: ProjectId, target: TargetRef) -> TargetInfo:
    f = finding_service.get_finding(session, project_id, target.ref)
    if f is None:
        raise AssistTargetError(target.kind, target.ref)
    uid = session.scalars(
        select(FindingModel.uid).where(FindingModel.row_id == f["finding_id"])
    ).one()
    return TargetInfo(
        kind="finding",
        ref=f["finding_uid"],
        uid=uid,
        title=f["title"],
        head_revision=None,  # у находки нет ревизий
        graph_ref=f"finding:{f['finding_uid']}",
        state=f["status"],
        privacy_refs=lens_context.finding_refs(session, project_id, f),
    )


def _open_finding_ops(info: TargetInfo, ops: tuple[str, ...]) -> tuple[str, ...]:
    """Закрытая, отклонённая или переведённая в задачу находка — только объяснение."""
    return ops if info.state == "open" else ()


# --- curator_item ------------------------------------------------------------------------


def _resolve_curator_item(session: Session, project_id: ProjectId, target: TargetRef) -> TargetInfo:
    item = curator_items.find_item(session, project_id, target.ref)
    refs = lens_context.mentioned_sources(session, project_id, target.ref)
    return TargetInfo(
        kind="curator_item",
        ref=target.ref,
        uid=None,  # у пункта очереди нет строки (§12.2)
        title=item["reason"],
        head_revision=None,
        graph_ref=None,  # в грамматике RFC 39 пункта очереди нет
        state=item["kind"],
        privacy_refs=refs,
    )


#: Операции generate по виду пункта; прочие виды — задача или вопрос.
_ITEM_OPS: Final[dict[str, tuple[str, ...]]] = {
    "link": ("link_retarget", "section_patch", "task_create"),
    "question_link": ("question_link_retarget", "task_create"),
}
_ITEM_OPS_DEFAULT: Final = ("task_create", "question_create")


def _item_ops(info: TargetInfo, ops: tuple[str, ...]) -> tuple[str, ...]:
    allowed = _ITEM_OPS.get(info.state or "", _ITEM_OPS_DEFAULT)
    return tuple(op for op in ops if op in allowed)


# --- revision ----------------------------------------------------------------------------


def _resolve_revision(session: Session, project_id: ProjectId, target: TargetRef) -> TargetInfo:
    if ".." in target.ref:  # сервиса диффа между ревизиями нет (§14.2)
        raise AssistTargetError(target.kind, target.ref, "диапазон ревизий не поддерживается")
    rev = revision_service.get(session, target.ref, project_id=project_id)
    if rev is None:
        raise AssistTargetError(target.kind, target.ref)
    owner = lens_context.revision_owner(session, project_id, rev)
    key = owner.partition(":")[2] if owner else f"#{rev.entity_id}"
    return TargetInfo(
        kind="revision",
        ref=rev.revision_id,
        uid=None,  # §12.2
        title=f"{rev.entity_kind.value} {key} · {rev.author}",
        head_revision=rev.revision_id,  # ревизия неизменяема
        graph_ref=None,
        privacy_refs=lens_context.revision_refs(session, project_id, rev, owner),
    )


# --- project -----------------------------------------------------------------------------


def _resolve_project(session: Session, project_id: ProjectId, target: TargetRef) -> TargetInfo:
    if target.ref:
        raise AssistTargetError(target.kind, target.ref, "у предмета project нет ref")
    project = session.get(ProjectModel, project_id)
    assert project is not None
    return TargetInfo(
        kind="project",
        ref="",
        uid=None,
        title=project.title or project.slug,
        head_revision=None,
        graph_ref=None,  # предмет — весь корпус: источники гейтит пакет поштучно
    )


# --- реестр ------------------------------------------------------------------------------


def _packet(
    s: Session,
    p: ProjectId,
    info: TargetInfo,
    target: TargetRef,
    chips: Sequence[ContextChip],
    policy: PrivacyPolicy,
    budget: ContextBudget,
    /,
    *,
    utterance: str | None = None,
) -> PacketResult:
    lens = LENSES[info.kind]
    return lens_context.build(
        s, p, lens, info, target, chips=chips, policy=policy, budget=budget, utterance=utterance
    )


def _no_checks(_s: Session, _p: int, _info: TargetInfo) -> list[Gap]:
    return []


def _no_remarks(_s: Session, _p: int, _info: TargetInfo) -> list[Remark]:
    return []


LENSES: Final[dict[str, Lens]] = {
    "question": Lens(
        name="question",
        target_kind=AssistTargetKind.QUESTION,
        resolve=_resolve_question,
        context=_packet,
        gaps=lambda s, p, i: question_gaps(s, p, i.ref),
        checks=question_checks,
        ops={
            "discuss": (),
            "generate": (
                "question_create",
                "question_update",
                "question_option_add",
                "question_option_update",
                "question_answer",
                "adr_create",
                "relate",
            ),
            "check": (),
        },
        read_tools=READ_TOOL_NAMES,
        turn_access="question",
        actions=(
            QuickAction(
                "propose_answer",
                "Предложить ответ",
                AssistMode.GENERATE,
                "Предложи ответ на вопрос, опираясь на источники.",
                op="question_answer",
            ),
            QuickAction(
                "draft_adr",
                "ADR-черновик",
                AssistMode.GENERATE,
                "Составь черновик ADR по этому вопросу.",
                op="adr_create",
            ),
        ),
        prompt="lenses/question.md",
    ),
    "document": Lens(
        name="document",
        target_kind=AssistTargetKind.DOCUMENT,
        resolve=_resolve_document,
        context=_packet,
        gaps=lambda s, p, i: document_gaps(s, p, i.ref),
        checks=document_checks,
        ops={
            "discuss": (),
            "generate": ("question_create", "section_patch", "section_add"),
            "check": (),
        },
        read_tools=READ_TOOL_NAMES,
        turn_access="writer",
        actions=(
            QuickAction(
                "missing_sections",
                "Недостающие разделы",
                AssistMode.GENERATE,
                "Каких разделов не хватает документу? Предложи недостающие.",
                op="section_add",
            ),
            # Кнопка на странице документа без секций (ASI-062, §16.6); в панели — тоже.
            QuickAction(
                "expand",
                "Развернуть документ",
                AssistMode.GENERATE,
                "Предложи недостающие секции документа отдельными предложениями section_add: "
                "по одному на секцию, с заголовком и телом. Опирайся на тип документа и его "
                "преамбулу.",
                op="section_add",
            ),
            # Кнопка в блоке комментариев документа (ASI-063, §16.6).
            QuickAction(
                "apply_comments",
                "Применить комментарии",
                AssistMode.GENERATE,
                "Переработай секции документа по открытым комментариям. На каждую затронутую "
                "секцию — одно предложение section_patch; в args.comment_ids перечисли учтённые "
                "комментарии.",
                op="section_patch",
            ),
            QuickAction(
                "check_readiness",
                "Проверить готовность",
                AssistMode.CHECK,
                "Проверь, готов ли документ к принятию.",
            ),
        ),
        prompt="lenses/document.md",
    ),
    "section": Lens(
        name="section",
        target_kind=AssistTargetKind.SECTION,
        resolve=_resolve_section,
        context=_packet,
        gaps=lambda s, p, i: section_gaps(s, p, i.ref),
        checks=section_checks,
        ops={"discuss": (), "generate": ("section_patch", "question_create"), "check": ()},
        read_tools=(
            "doc_section_get",
            "doc_get",
            "relations",
            "revision_list",
            "revision_get",
            "ctx_search",
            "code_excerpt",
        ),
        turn_access="writer",
        actions=(
            QuickAction(
                "explain", "Объяснить", AssistMode.DISCUSS, "Объясни эту секцию простыми словами."
            ),
            QuickAction(
                "shorten",
                "Сократить",
                AssistMode.GENERATE,
                "Сократи секцию без потери смысла: одно предложение section_patch с новым телом.",
                op="section_patch",
            ),
            QuickAction(
                "check_revision",
                "Сверить с ревизией",
                AssistMode.CHECK,
                "Сверь секцию с предыдущей ревизией: что изменилось и не потерялось ли важное.",
            ),
        ),
        prompt="lenses/section.md",
    ),
    "task": Lens(
        name="task",
        target_kind=AssistTargetKind.TASK,
        resolve=_resolve_task,
        context=_packet,
        gaps=lambda s, p, i: task_gaps(s, p, i.ref),
        checks=_no_remarks,
        ops={
            "discuss": (),
            "generate": ("task_update", "task_add_dependency", "question_create"),
            "check": (),
        },
        read_tools=(
            "task_get",
            "context_get",
            "relations",
            "doc_get",
            "doc_section_get",
            "question_get",
            "ctx_search",
            "code_excerpt",
            "activity_list",
        ),
        turn_access="writer",
        actions=(
            QuickAction(
                "acceptance",
                "Критерии приёмки",
                AssistMode.GENERATE,
                "Предложи проверяемые критерии приёмки чеклистом: одно предложение task_update "
                "с полем acceptance.",
                op="task_update",
            ),
            QuickAction(
                "split_blocker",
                "Разложить блокер",
                AssistMode.DISCUSS,
                "Что блокирует задачу и как это разложить на шаги?",
            ),
        ),
        prompt="lenses/task.md",
        ops_filter=_open_task_ops,
    ),
    "plan": Lens(
        name="plan",
        target_kind=AssistTargetKind.PLAN,
        resolve=_resolve_plan,
        context=_packet,
        gaps=lambda s, p, i: plan_gaps(s, p, i.ref),
        checks=plan_checks,
        ops={
            "discuss": (),
            "generate": ("task_create", "task_add_dependency", "question_create"),
            "check": (),
        },
        read_tools=("context_get", "task_get", "relations", "doc_get", "ctx_search"),
        turn_access="writer",
        actions=(
            QuickAction(
                "decomposition_gaps",
                "Дыры в декомпозиции",
                AssistMode.GENERATE,
                "Найди дыры в декомпозиции плана: секции без задач, недостающие шаги и рёбра "
                "зависимостей. Новые задачи — предложениями task_create в секции этого плана.",
                op="task_create",
            ),
        ),
        prompt="lenses/plan.md",
    ),
    "story": Lens(
        name="story",
        target_kind=AssistTargetKind.STORY,
        resolve=_resolve_story,
        context=_packet,
        gaps=lambda s, p, i: story_gaps(s, p, i.ref),
        checks=_no_remarks,
        ops={
            "discuss": (),
            "generate": (
                "story_add_criterion",
                "scenario_create",
                "task_create",
                "question_create",
            ),
            "check": (),
        },
        read_tools=(
            "story_get",
            "context_get",
            "task_get",
            "relations",
            "doc_get",
            "doc_section_get",
            "ctx_search",
        ),
        turn_access="writer",
        actions=(
            QuickAction(
                "criteria",
                "Критерии",
                AssistMode.GENERATE,
                "Предложи недостающие проверяемые критерии приёмки истории: по одному "
                "предложению story_add_criterion на критерий.",
                op="story_add_criterion",
            ),
            # Замена формы генерации задач (ADO-147, RFC 37 §20.3)
            QuickAction(
                "tasks",
                "Задачи по истории",
                AssistMode.GENERATE,
                "Предложи задачи, реализующие историю: по одному предложению task_create на "
                "задачу, план и секция — из пакета контекста.",
                op="task_create",
            ),
        ),
        prompt="lenses/story.md",
    ),
    "adr": Lens(
        name="adr",
        target_kind=AssistTargetKind.ADR,
        resolve=_resolve_adr,
        context=_packet,
        gaps=lambda s, p, i: adr_gaps(s, p, i.ref),
        checks=adr_checks,
        ops={"discuss": (), "generate": ("adr_update", "relate", "question_create"), "check": ()},
        read_tools=(
            "adr_get",
            "context_get",
            "relations",
            "task_get",
            "question_get",
            "doc_section_get",
            "ctx_search",
        ),
        turn_access="writer",
        actions=(
            QuickAction(
                "alternatives",
                "Альтернативы",
                AssistMode.GENERATE,
                "Разверни рассмотренные альтернативы решения: одно предложение adr_update, "
                "поле alternatives блоками с цитатами.",
                op="adr_update",
            ),
            QuickAction(
                "consequences",
                "Последствия",
                AssistMode.GENERATE,
                "Разверни последствия решения и критерии пересмотра: одно предложение "
                "adr_update, поле consequences блоками с цитатами.",
                op="adr_update",
            ),
        ),
        prompt="lenses/adr.md",
        ops_filter=_proposed_adr_ops,
    ),
    "finding": Lens(
        name="finding",
        target_kind=AssistTargetKind.FINDING,
        resolve=_resolve_finding,
        context=_packet,
        gaps=_no_checks,
        checks=_no_remarks,
        ops={
            "discuss": (),
            "generate": ("task_create", "finding_dismiss", "question_create"),
            "check": (),
        },
        read_tools=(
            "finding_get",
            "code_excerpt",
            "doc_get",
            "doc_section_get",
            "relations",
            "task_get",
            "ctx_search",
        ),
        turn_access="writer",
        actions=(
            QuickAction(
                "cause_fix",
                "Причина и починка",
                AssistMode.DISCUSS,
                "Объясни находку: в чём причина и как её починить.",
            ),
        ),
        prompt="lenses/finding.md",
        ops_filter=_open_finding_ops,
    ),
    "curator_item": Lens(
        name="curator_item",
        target_kind=AssistTargetKind.CURATOR_ITEM,
        resolve=_resolve_curator_item,
        context=_packet,
        gaps=_no_checks,
        checks=_no_remarks,
        ops={
            "discuss": (),
            "generate": (
                "link_retarget",
                "doc_set_node",
                "question_link_retarget",
                "section_patch",
                "finding_dismiss",
                "task_create",
                "question_create",
            ),
            "check": (),
        },
        read_tools=(
            "doc_get",
            "doc_section_get",
            "question_get",
            "relations",
            "revision_list",
            "revision_get",
            "task_get",
            "ctx_search",
            "activity_list",
        ),
        turn_access="writer",
        actions=(
            QuickAction(
                "why_priority",
                "Почему в приоритете",
                AssistMode.DISCUSS,
                "Почему этот пункт стоит в очереди куратора и чем грозит, если его не закрыть?",
            ),
            QuickAction(
                "close_draft",
                "Черновик закрытия",
                AssistMode.GENERATE,
                "Подготовь черновик закрытия пункта: предложения, которые его снимут.",
            ),
        ),
        prompt="lenses/curator_item.md",
        ops_filter=_item_ops,
    ),
    "revision": Lens(
        name="revision",
        target_kind=AssistTargetKind.REVISION,
        resolve=_resolve_revision,
        context=_packet,
        gaps=_no_checks,
        checks=revision_checks,
        ops={"discuss": (), "generate": ("revision_annotate", "question_create"), "check": ()},
        read_tools=(
            "revision_get",
            "revision_list",
            "activity_list",
            "doc_get",
            "doc_section_get",
            "task_get",
            "relations",
            "ctx_search",
        ),
        turn_access="writer",
        actions=(
            QuickAction(
                "explain_changes",
                "Объяснить изменения",
                AssistMode.DISCUSS,
                "Объясни, что изменилось в этой ревизии и зачем.",
            ),
            QuickAction(
                "author_questions",
                "Вопросы автору",
                AssistMode.GENERATE,
                "Сформулируй вопросы автору правки: одно предложение revision_annotate с кратким "
                "summary и не больше пяти questions, каждый привязан к месту диффа.",
                op="revision_annotate",
            ),
        ),
        prompt="lenses/revision.md",
    ),
    "project": Lens(
        name="project",
        target_kind=AssistTargetKind.PROJECT,
        resolve=_resolve_project,
        context=_packet,
        gaps=_no_checks,
        checks=_no_remarks,
        ops={"discuss": (), "generate": ("question_create",), "check": ()},
        read_tools=READ_TOOL_NAMES,
        turn_access="writer",
        actions=(),
        prompt="lenses/project.md",
    ),
}


def lens_for(target: TargetRef) -> Lens:
    lens = LENSES.get(target.kind)
    if lens is None:
        raise AssistTargetError(
            target.kind, target.ref, "нет линзы; доступны: " + ", ".join(sorted(LENSES))
        )
    return lens


def has_checks(lens: Lens) -> bool:
    """У линзы есть детерминированные правила режима check (ASI-078, ASI-079)."""
    return lens.checks is not _no_remarks


def ops_for(lens: Lens, info: TargetInfo, ops: tuple[str, ...]) -> tuple[str, ...]:
    """Операции хода, суженные по состоянию предмета (``Lens.ops_filter``)."""
    return lens.ops_filter(info, ops) if lens.ops_filter is not None else ops


def resolve_target(
    session: Session, project_id: ProjectId, target: TargetRef
) -> tuple[Lens, TargetInfo]:
    lens = lens_for(target)
    return lens, lens.resolve(session, project_id, target)
