"""Формы пакета ``context_get``: общие для сервиса, MCP, REST и ассистента.

Порядок ключей здесь — порядок ключей ответа: pydantic (FastMCP, FastAPI) пересобирает
словарь по объявлению и молча выбрасывает необъявленное. Поэтому у каждой формы записи
свой ``TypedDict`` со всеми обязательными ключами, а не один общий с ``total=False``.
"""

from __future__ import annotations

from typing import Literal, NotRequired, TypedDict

from cod_doc.core.reindex import SearchHit  # noqa: TC001 — pydantic читает в рантайме
from cod_doc.services.serializers import PersonaRefPayload  # noqa: TC001

#: Слоты ``related``, которые заполняются карточками (``semantic`` — отдельно).
type RelatedSlot = Literal[
    "documents",
    "tasks",
    "stories",
    "dependencies",
    "adrs",
    "commits",
    "vision",
    "questions",
    "scenarios",
    "code",
    "design",
]


# ── target_summary: по форме на вид цели ──────────────────────────────────────


class DocumentTargetSummary(TypedDict):
    title: str
    type: str
    status: str
    owner: str | None
    sensitivity: str
    path: str


class TaskTargetSummary(TypedDict):
    title: str
    status: str
    type: str
    priority: str
    task_id: str


class PlanTargetSummary(TypedDict):
    scope: str
    module_id: str | None
    done: int
    total: int


class ModuleTargetSummary(TypedDict):
    module_id: str
    name: str
    status: str


class QuestionTargetSummary(TypedDict):
    question_id: str
    title: str
    status: str
    owner: str | None


class AdrTargetSummary(TypedDict):
    adr_id: str
    title: str
    status: str
    decided_at: str | None
    topic: str | None


class StoryTargetSummary(TypedDict):
    story_id: str
    persona: str
    acted_by: list[PersonaRefPayload]
    concerns: list[PersonaRefPayload]
    status: str
    priority: str
    section: str | None


type TargetSummary = (
    DocumentTargetSummary
    | TaskTargetSummary
    | PlanTargetSummary
    | ModuleTargetSummary
    | QuestionTargetSummary
    | AdrTargetSummary
    | StoryTargetSummary
)


# ── core ──────────────────────────────────────────────────────────────────────


class SectionExcerpt(TypedDict):
    anchor: str
    heading: str
    excerpt: str


class TaskModuleHead(TypedDict):
    key: str
    title: str


class StoryModuleHead(TypedDict):
    key: str
    title: str
    spec_doc_key: str | None
    responsibility: str | None
    out_of_scope: str | None


class PlanProgress(TypedDict):
    done: int
    total: int


class QuestionOptionCard(TypedDict):
    label: str
    body: str
    chosen: bool


class ScenarioCard(TypedDict):
    scenario_id: str
    title: str
    kind: str
    status: str
    evidence: None


class CriterionCard(TypedDict):
    position: int
    text: str
    met: bool
    scenarios: NotRequired[list[ScenarioCard]]


class ContextCore(TypedDict, total=False):
    sections: list[SectionExcerpt]
    description: str
    acceptance: str
    narrative: str
    module: TaskModuleHead | StoryModuleHead
    plan_progress: PlanProgress
    spec_sections: list[SectionExcerpt]
    question: str
    context: str
    options: list[QuestionOptionCard]
    answer: str
    decision: str
    alternatives: str
    consequences: str
    criteria: list[CriterionCard]
    master_excerpt: str
    master_stale: bool


# ── related ───────────────────────────────────────────────────────────────────


class DocumentCard(TypedDict):
    kind: Literal["document"]
    doc_key: str
    path: str
    title: str
    why: str


class TaskDocCard(TypedDict):
    kind: Literal["task_doc"]
    key: str
    title: str
    why: str


class AdrCard(TypedDict):
    kind: Literal["adr"]
    adr_id: str
    title: str
    status: str
    why: str


class DocumentLinkCard(TypedDict):
    doc_key: str
    title: str
    type: str
    why: str


class StoryCard(TypedDict):
    story_id: str
    persona: str
    acted_by: list[PersonaRefPayload]
    concerns: list[PersonaRefPayload]
    why: str


class OpenTaskCard(TypedDict):
    task_id: str
    title: str
    status: str
    why: str


class DependencyCard(TypedDict):
    task_id: str
    title: str
    status: str
    depth: int
    direction: Literal["blocks", "blocked_by"]


class RelationCard(TypedDict):
    """Связь из графа RFC 39; у задач, сценариев и вопросов карточка шире."""

    ref: str
    title: str | None
    why: str
    resolved: bool


class TaskRelationCard(RelationCard):
    """Поля задачи — ``None``, когда задачи по ссылке в БД нет."""

    task_id: str
    status: str | None
    type: str | None
    priority: str | None


class TaskBlockerCard(TypedDict):
    task_id: str
    status: str


class StoryTaskRelationCard(TaskRelationCard):
    """Задача в пакете истории; ``blocked_by`` — незакрытые задачи, которых она ждёт.

    Последние три ключа есть только на L2 и только у открытой задачи. ``texts_truncated``
    — тексты урезаны или не вошли в бюджет, полные отдаёт ``task_get``; ``None`` при
    ``False`` значит, что поле у задачи пустое.
    """

    blocked_by: list[TaskBlockerCard]
    description: NotRequired[str | None]
    acceptance: NotRequired[str | None]
    texts_truncated: NotRequired[bool]


class ScenarioRelationCard(RelationCard):
    """Оборванная ссылка на сценарий держит ту же форму с ``None``."""

    scenario_id: str
    kind: str | None
    status: str | None
    evidence: None


class QuestionRelationCard(RelationCard):
    question_id: str
    status: str
    priority: str
    resolution: str | None
    resolved_by_adr: str | None


class AdrRelationCard(RelationCard):
    """ADR задачи в пакете истории (L2)."""

    adr_id: str
    status: str


class StoryTaskDocCard(TaskDocCard):
    """Документ задачи истории (L2): читается ``task_doc_get(task_id, key)``."""

    task_id: str


class VisionCard(RelationCard):
    """Откуда выведена история (L2): ``excerpt`` — начало раздела или документа."""

    doc_key: str
    anchor: str | None
    excerpt: str


class DesignCard(RelationCard):
    """Макет истории или её критерия; ``note`` — пояснение связи, имени у узла нет."""

    note: str | None


class CommitCard(TypedDict):
    """Коммит задач истории (L2); ``title`` — ``None``, если ``git log`` не импортирован.

    ``ts`` — дата коммита, без импорта — время закрытия задачи.
    """

    sha: str
    title: str | None
    why: str
    task_ids: list[str]
    ts: str | None


type RelatedEntry = (
    DocumentCard
    | TaskDocCard
    | StoryTaskDocCard
    | AdrCard
    | DocumentLinkCard
    | StoryCard
    | OpenTaskCard
    | DependencyCard
    | RelationCard
    | TaskRelationCard
    | StoryTaskRelationCard
    | ScenarioRelationCard
    | QuestionRelationCard
    | AdrRelationCard
    | CommitCard
    | VisionCard
    | DesignCard
)


class ContextRelated(TypedDict, total=False):
    documents: list[RelatedEntry]
    tasks: list[RelatedEntry]
    stories: list[RelatedEntry]
    dependencies: list[RelatedEntry]
    adrs: list[RelatedEntry]
    commits: list[RelatedEntry]
    vision: list[RelatedEntry]
    questions: list[RelatedEntry]
    scenarios: list[RelatedEntry]
    code: list[RelatedEntry]
    design: list[RelatedEntry]
    semantic: list[SearchHit]


# ── hints / meta / пакет ──────────────────────────────────────────────────────


class OpenQuestionHint(TypedDict):
    question_id: str
    title: str
    status: str
    priority: str
    relation: str | None


class ContextHints(TypedDict):
    next_best_reads: list[str]
    open_questions: list[OpenQuestionHint]
    plan_progress: NotRequired[PlanProgress]


class ContextMetaPayload(TypedDict):
    depth: str
    effective_depth: str
    tokens_used: int
    truncated: bool
    related_total: dict[RelatedSlot, int]
    generated_at: str


class ContextPayload(TypedDict):
    target_summary: TargetSummary
    core: ContextCore
    related: ContextRelated
    hints: ContextHints
    meta: ContextMetaPayload
