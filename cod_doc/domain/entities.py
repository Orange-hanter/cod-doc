"""Domain entities — pure dataclasses, no SQLAlchemy or other infra imports."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Final, Literal, NotRequired, Protocol, TypedDict

# Рантайм-импорт: pydantic разворачивает ``AssistPayload`` в ответах тулов.
from cod_doc.domain.json_types import JsonObject, JsonValue

if TYPE_CHECKING:
    from datetime import datetime

    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonObject, YamlValue


class DocumentType(StrEnum):
    """Catalogue of document types cod-doc can store.

    Two groups, one enum:

    - **Native (cod-doc's own)** — the shapes the generator, the plan exporter
      and the ADR tooling produce themselves.
    - **Corpus types (ADO-015 / RFC 22 §4)** — shapes that already exist in
      real repositories cod-doc imports: this repo's own ``capability`` and
      ``audit-report`` documents, plus the pilots' ``design`` / ``journal`` /
      ``plan`` / ``analysis`` / ``research`` / ``audit``. Before ADO-015 an
      import coerced every one of them into ``module-spec`` in silence.

    ``document.type`` is ``VARCHAR(32)`` without a CHECK constraint or a
    database ENUM, so adding a value here needs no schema migration — only the
    data migration ``0026_document_type_recoercion``, which repairs rows that
    were coerced before the value existed.
    """

    MODULE_SPEC = "module-spec"
    MODULE_SUBDOC = "module-subdoc"
    EXECUTION_PLAN = "execution-plan"
    TASK_SECTION = "task-section"
    EXECUTION_LOG = "execution-log"
    STANDARD = "standard"
    ARCHITECTURE = "architecture"
    VISION = "vision"
    GUIDE = "guide"
    USER_STORY = "user-story"
    DECISION = "decision"
    OPEN_QUESTION = "open-question"
    REDIRECT = "redirect"
    # ADO-015: types found in the corpus, previously coerced to module-spec.
    DESIGN = "design"
    AUDIT = "audit"
    AUDIT_REPORT = "audit-report"
    JOURNAL = "journal"
    PLAN = "plan"
    ANALYSIS = "analysis"
    RESEARCH = "research"
    CAPABILITY = "capability"
    # Projection of the ``scenario`` tables — one file per capability. Generated
    # by ``scenario_service.export``; never authored by hand.
    SCENARIO_SET = "scenario-set"
    # ADO-238: two genres this repo was already writing under names the enum
    # did not know, so every import folded them into ``module-spec``.
    # ``index`` — a navigation document whose body is a map of other documents
    # (MASTER, ROADMAP, a catalogue README); it was authored as
    # ``documentation-master`` / ``roadmap-index`` / ``reference``.
    # ``rfc`` — a numbered change proposal under ``proposals/``, authored as
    # ``proposal`` / ``ux-proposal`` / ``tech-proposal``. Its own lifecycle
    # (accepted / implemented / superseded) is research 2026-09-30, not here:
    # ``document.status`` keeps the shared vocabulary.
    INDEX = "index"
    RFC = "rfc"


class DocumentStatus(StrEnum):
    DRAFT = "draft"
    REVIEW = "review"
    ACTIVE = "active"
    # A document the project treats as the source of truth on its subject, not
    # merely one that is current. Added by ADO-092 for the same reason ADO-015
    # added eight document types: real corpora were authoring it, and every
    # import turned it into `draft` — in one pilot, 36 documents including all
    # 24 ADRs and the canonical architecture document.
    #
    # `active` was not a sufficient home for it. The distinction the projects
    # draw is between "in force" and "settles disagreements", and collapsing
    # the second into the first loses the only thing the status was written to
    # say.
    AUTHORITATIVE = "authoritative"
    # Terminal statuses of documents that describe finite work, added by
    # ADO-218. `resolved` closes an audit report (its findings are dealt with,
    # the report stays valid), `done` closes a plan or a sprint. Both lived in
    # the alias table as `active`, and that collapse is the loss ADO-092
    # describes: the DB could not tell a closed audit from a live one, and the
    # 45 files in this repo that said so on disk showed up as metadata drift.
    # Neither is `deprecated` — a finished document is not a withdrawn one.
    RESOLVED = "resolved"
    DONE = "done"
    DEPRECATED = "deprecated"


class Sensitivity(StrEnum):
    PUBLIC = "public"
    INTERNAL = "internal"
    CONFIDENTIAL = "confidential"
    RESTRICTED = "restricted"


class LinkKind(StrEnum):
    CANONICAL = "canonical"
    WIKI = "wiki"
    MARKDOWN = "markdown"
    URL = "url"
    TASK = "task"
    STORY = "story"
    SECTION = "section"
    CODE = "code"
    ADR = "adr"


class TaskStatus(StrEnum):
    """7-state taxonomy from proposal 08.

    Legacy aliases (kept for backward compat with existing tasks/tests):
    - PENDING ≡ TODO  (semantically — "ready to work, not picked up")
    - IN_PROGRESS uses hyphen ("in-progress") for legacy; new code may
      use IN_PROGRESS_NEW ("in_progress") interchangeably via the
      state-machine normaliser.
    """

    # New canonical taxonomy (proposal 08).
    BACKLOG = "backlog"
    TODO = "todo"
    IN_PROGRESS_NEW = "in_progress"
    IN_REVIEW = "in_review"
    BLOCKED = "blocked"
    CANCELLED = "cancelled"

    # Legacy values — still valid, mapped to new semantics.
    PENDING = "pending"
    IN_PROGRESS = "in-progress"

    # Канонический статус, лежащий не в своей группе: `done` не алиас (его нет
    # в `TASK_STATUS_ALIASES`), он седьмой бакет таксономии. Член оставлен на
    # месте намеренно — порядок членов enum виден снаружи (`[s.value for s in
    # TaskStatus]` в CLI-choices и в сгенерированном zsh-дополнении), а смысла
    # в перестановке ровно на один комментарий.
    DONE = "done"


#: Легаси-написание → канонический бакет.
#:
#: Карта живёт здесь, а не в `services/task_status_machine.py`, потому что это
#: свойство самого перечисления, и читать её нужно в том числе из `infra`:
#: репозиторий фильтрует по статусу, а импортировать `services` из `infra`
#: запрещено слоями (ADO-182). `task_status_machine` её ре-экспортирует, так
#: что прежние читатели (`mcp/tools/agent_tools.py`,
#: `mcp/tools/context_tools.py`) ничего не замечают.
TASK_STATUS_ALIASES: Final[dict[str, str]] = {
    "pending": "todo",
    "in-progress": "in_progress",
    # Остальные новые имена уже канонические.
}


def canonical_task_status(status: str | TaskStatus) -> str:
    """Свести легаси- или каноническое написание к каноническому бакету."""
    raw = status.value if isinstance(status, TaskStatus) else str(status)
    return TASK_STATUS_ALIASES.get(raw, raw)


def equivalent_task_statuses(status: str | TaskStatus) -> frozenset[str]:
    """Все ХРАНИМЫЕ написания, означающие тот же бакет, что и ``status``.

    Нужна фильтрам: в базе одновременно лежат и `pending`, и `todo`, и это
    один бакет по смыслу. Сравнение точной строкой резало класс
    эквивалентности — запрос «что готово к работе» возвращал либо 123 задачи,
    либо 6, но никогда 129 (ADO-182).
    """
    bucket = canonical_task_status(status)
    values = {bucket} | {raw for raw, canon in TASK_STATUS_ALIASES.items() if canon == bucket}
    return frozenset(values)


class TaskType(StrEnum):
    FEATURE = "feature"
    TEST = "test"
    BUG = "bug"
    REFACTOR = "refactor"
    MIGRATION = "migration"
    DOCS = "docs"
    CHORE = "chore"


class Priority(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class AffectedFileKind(StrEnum):
    SOURCE = "source"
    TEST = "test"
    MIGRATION = "migration"
    CONFIG = "config"


class AffectsFilesMode(StrEnum):
    """Режим правки ``affects_files`` (AFT-021).

    Живёт в domain, а не в `task_service`: CLI берёт его на уровне модуля, а
    `import cod_doc.cli` не должен тянуть SQLAlchemy (ADO-179).
    """

    REPLACE = "replace"  # набор становится ровно переданным; [] очищает
    ADD = "add"
    REMOVE = "remove"


#: Значения `AffectsFilesMode` для ``click.Choice`` и сообщений об ошибке.
AFFECTS_FILES_MODES: tuple[str, ...] = tuple(m.value for m in AffectsFilesMode)


class UserStoryStatus(StrEnum):
    """Переходы — ``services/story_status_machine.py``; порядок членов — порядок показа."""

    DRAFT = "draft"
    READY = "ready"
    IN_PROGRESS = "in_progress"
    IN_REVIEW = "in_review"
    ACCEPTED = "accepted"  # человек принял результат (COR-033), а не «согласовано»
    DELIVERED = "delivered"
    DEFERRED = "deferred"


#: В чём история может быть создана. В domain, а не в машине состояний, — из-за
#: ``click.Choice``: `import cod_doc.cli` не тянет services (ADO-179).
STORY_INITIAL_STATUSES: Final = (
    UserStoryStatus.DRAFT,
    UserStoryStatus.READY,
    UserStoryStatus.DEFERRED,
)


class MilestoneHorizon(StrEnum):
    """Когда браться за веху (RFC 43 §8.7). Порядок членов — порядок показа."""

    NOW = "now"
    NEXT = "next"
    LATER = "later"


class PersonaKind(StrEnum):
    """Вид роли справочника (RFC 42 §3.1)."""

    HUMAN = "human"  # пользователь продукта
    INTERNAL = "internal"  # сотрудник команды продукта
    SYSTEM = "system"  # правило системы без живого исполнителя
    EVERYONE = "everyone"  # «любой пользователь»: своя группа, не размножается


class StoryLinkKind(StrEnum):
    TASK = "task"
    DOCUMENT = "document"
    MODULE = "module"


class StoryRelation(StrEnum):
    IMPLEMENTED_BY = "implemented_by"
    SPECIFIED_IN = "specified_in"
    OWNED_BY = "owned_by"


class ADRStatus(StrEnum):
    """ADR lifecycle (ADR-001 / cycle-5).

    Canonical: proposed → accepted → (optionally) superseded | deprecated.
    Rejected is for "considered but explicitly declined" decisions.
    """

    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    SUPERSEDED = "superseded"
    DEPRECATED = "deprecated"
    REJECTED = "rejected"


class ADRRelationKind(StrEnum):
    """Связи ADR→ADR (``adr_relation.kind``)."""

    AMENDS = "amends"
    DEPENDS_ON = "depends_on"


class ADRTaskRelation(StrEnum):
    """Роль задачи по отношению к ADR (``adr_task.relation``)."""

    IMPLEMENTS = "implements"
    INVALIDATES = "invalidates"
    DISCOVERS = "discovers"
    RELATES = "relates"


class ApprovalType(StrEnum):
    """Что решает человек (proposal 12; ``doc_patch`` — ACU-008)."""

    PLAN_REVIEW = "plan_review"
    RISKY_ACTION = "risky_action"
    FM_ESCALATION = "fm_escalation"
    BUDGET = "budget"
    MANUAL = "manual"
    DOC_PATCH = "doc_patch"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    CANCELLED = "cancelled"
    EXPIRED = "expired"


class ApprovalDecision(StrEnum):
    APPROVE = "approve"
    DENY = "deny"


class FindingStatus(StrEnum):
    """RFC 22 §3.2; ``dismissed`` и ``promoted`` терминальны."""

    OPEN = "open"
    RESOLVED = "resolved"
    DISMISSED = "dismissed"
    PROMOTED = "promoted"


class FindingSeverity(StrEnum):
    """Серьёзность, которую ставят производители cod-doc.

    Колонка ``finding.severity`` остаётся строкой: внешние экспорты и старые
    строки несут и другие написания.
    """

    CRITICAL = "critical"
    MAJOR = "major"
    MINOR = "minor"
    INFO = "info"


class StructureFindingStatus(StrEnum):
    """Жизненный цикл структурной находки (RFC 24 §13)."""

    OPEN = "open"
    IN_PROGRESS = "in_progress"
    PENDING_VERIFY = "pending_verify"
    RESOLVED = "resolved"
    SUPERSEDED = "superseded"


class DocCodeClaimKind(StrEnum):
    """Что документ утверждает о коде (RFC 24 §8)."""

    ENTITY_EXISTS = "entity_exists"
    EXPORTS = "exports"
    SIGNATURE = "signature"
    DEPENDS_ON = "depends_on"
    FORBIDS_DEPENDENCY = "forbids_dependency"
    SCENARIO = "scenario"


class DocCodeClaimStatus(StrEnum):
    DRAFT = "draft"
    CONFIRMED = "confirmed"
    RETIRED = "retired"


class StructurePayloadKind(StrEnum):
    """Поле ``kind`` посылок структурного протокола (RFC 24)."""

    FACTS = "structure_facts"
    ASSESSMENT = "structure_assessment"
    OBLIGATIONS = "obligations_export"


class RepoSymbolKind(StrEnum):
    """Символы, которые находит разбор Python в ``repo_index_service``."""

    FUNCTION = "function"
    CLASS = "class"
    METHOD = "method"
    CONSTANT = "constant"


class RoutineTrigger(StrEnum):
    CRON = "cron"
    MANUAL = "manual"
    EVENT = "event"


class OnFinding(StrEnum):
    CREATE_TASK = "create_task"
    UPDATE_EXISTING_TASK = "update_existing_task"
    COMMENT_ONLY = "comment_only"


class RoutineConcurrency(StrEnum):
    SKIP = "skip"
    QUEUE = "queue"
    PARALLEL = "parallel"


class RoutineCatchUp(StrEnum):
    SKIP = "skip"
    RUN_LATEST = "run_latest"
    RUN_ALL = "run_all"


class RoutineRunStatus(StrEnum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


class AgentRunStatus(StrEnum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class ScenarioKind(StrEnum):
    """Test-scenario shapes, taken verbatim from [RFC 24 §9].

    The vocabulary is owned by RFC 24 and must not be extended locally: the
    structure producer in ai-reviewer emits assessments keyed by these very
    names, so a divergent value here would silently fail to join.
    """

    HAPPY_PATH = "happy_path"
    ERROR_PATH = "error_path"
    BOUNDARY_VALUE = "boundary_value"
    INVARIANT = "invariant"
    INTEGRATION = "integration"


class ScenarioStatus(StrEnum):
    """Claim status of a scenario — [RFC 24 §8], not §9 coverage.

    RFC 24 draws a hard line between two halves:

    - **intention** (this enum) — a claim authored by a human or an agent:
      ``draft`` while it is being written, ``confirmed`` once someone stands
      behind it, ``retired`` when it no longer applies. ``retired`` is a
      deliberate cod-doc extension of the RFC's ``draft | confirmed`` pair:
      scenario ids are never reused, so retirement needs its own value.
    - **evidence** (NOT this enum) — whether a test actually proves the claim.
      RFC 24 §9's ``covered | partial | missing | unverifiable`` are *derived*
      from producer evidence under hard rules (an aggregate-LCOV ceiling, a
      ``statusReason`` on every verdict, ``unresolved`` never decaying into
      ``missing``). Those rules are unenforceable if a human can type the
      verdict, so coverage never becomes a column here: STR-002 stores it in a
      separate append-only ``scenario_assessment`` keyed on ``scenario.row_id``.
    """

    DRAFT = "draft"
    CONFIRMED = "confirmed"
    RETIRED = "retired"


class ScenarioRunVerdict(StrEnum):
    """Что увидел человек, пройдя сценарий руками (COR-046, RFC 43 §8.4).

    Не вердикт RFC 24 §9: тот выводит продюсер из тестов, этот ставит человек.
    """

    PASSED = "passed"
    FAILED = "failed"
    NOT_CHECKED = "not_checked"


class ScenarioProvenance(StrEnum):
    """Who authored the claim — [RFC 24 §8]."""

    MANUAL = "manual"
    AGENT = "agent"
    IMPORT = "import"


class ScenarioLinkKind(StrEnum):
    """What a scenario can point at.

    ``CRITERION`` references one ``story_acceptance`` row as
    ``<story_id>#<position>`` — the seam that lets a later change give
    ``story_coverage`` a test dimension without touching that table.
    """

    TASK = "task"
    STORY = "story"
    DOCUMENT = "document"
    CRITERION = "criterion"


class ScenarioRelation(StrEnum):
    VERIFIES = "verifies"
    SPECIFIED_IN = "specified_in"
    EXERCISED_BY = "exercised_by"


class QuestionStatus(StrEnum):
    """Жизненный цикл открытого вопроса (decisions-and-questions §2).

    ``resolved`` — на вопрос есть ответ (часто со ссылкой на ADR);
    ``dropped`` — вопрос снят без ответа: потерял смысл или поглощён другим.
    Оба терминальны только по умолчанию: ``reopen`` возвращает в ``open``.
    """

    OPEN = "open"
    RESOLVED = "resolved"
    DROPPED = "dropped"


class QuestionLinkKind(StrEnum):
    """На что может ссылаться вопрос.

    ``code`` адресует файл проекта: ``to_ref`` = ``path`` или
    ``path#symbol`` / ``path#L10-L20`` — тот же фрагмент, что у ``link`` вида
    ``code``; ``section`` — ``<doc_key>#<anchor>``; ``url`` — внешний адрес,
    существование которого не проверяется.
    """

    DOCUMENT = "document"
    SECTION = "section"
    TASK = "task"
    ADR = "adr"
    STORY = "story"
    SCENARIO = "scenario"
    FINDING = "finding"
    CODE = "code"
    URL = "url"


class QuestionRelation(StrEnum):
    """Роль цели по отношению к вопросу.

    ``about`` — вопрос касается цели; ``blocks`` — вопрос блокирует цель
    (задачу, историю); ``addressed_by`` — цель (обычно задача) работает над
    ответом; ``resolved_by`` — цель (обычно ADR) и есть ответ; ``see_also`` —
    просто связанное.
    """

    ABOUT = "about"
    BLOCKS = "blocks"
    ADDRESSED_BY = "addressed_by"
    RESOLVED_BY = "resolved_by"
    SEE_ALSO = "see_also"


class ModuleStatus(StrEnum):
    PROPOSED = "proposed"
    ACTIVE = "active"
    DEPRECATED = "deprecated"


class EntityKind(StrEnum):
    DOCUMENT = "document"
    SECTION = "section"
    TASK = "task"
    TASK_DOC = "task_doc"
    PLAN = "plan"
    STORY = "story"
    # ADO-143: у секции своя нумерация row_id, поэтому свой kind. Писать её
    # ревизии под STORY нельзя: пара (kind, entity_id) — единственный адрес
    # ревизии, и секция row_id=1 села бы в историю истории row_id=1.
    STORY_SECTION = "story_section"
    # ADO-116: то же, что STORY_SECTION, но для разделов дерева документации —
    # своя нумерация row_id требует своего kind.
    DOC_NODE = "doc_node"
    # ADO-201 (RFC 26 §3.1): у секции плана своя нумерация row_id (логика
    # ADO-143), поэтому писать её ревизии под PLAN нельзя — секция row_id=1
    # села бы в историю плана row_id=1.
    PLAN_SECTION = "plan_section"
    LINK = "link"
    MODULE = "module"
    ADR = "adr"
    # ARG-008: полка реестра ADR — своя нумерация row_id (логика ADO-143).
    ADR_TOPIC = "adr_topic"
    SCENARIO = "scenario"
    QUESTION = "question"
    RELEASE = "release"
    MILESTONE = "milestone"


class ContextTargetKind(StrEnum):
    """Вид цели пакета ``context_get``."""

    DOCUMENT = "document"
    TASK = "task"
    PLAN = "plan"
    MODULE = "module"
    QUESTION = "question"
    ADR = "adr"
    STORY = "story"


class ContextDepth(StrEnum):
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class SearchScope(StrEnum):
    """Виды записей полнотекстового индекса."""

    TASK = "task"
    DOC = "doc"
    STORY = "story"
    ADR = "adr"
    FINDING = "finding"
    QUESTION = "question"
    ASSIST = "assist"


class CommentStatus(StrEnum):
    OPEN = "open"
    RESOLVED = "resolved"
    APPLIED = "applied"


class SuggestionState(StrEnum):
    """Предложение куратора, ссылки или связи структуры: ждёт решения человека."""

    PENDING = "pending"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


class ActorKind(StrEnum):
    """ADR-012: канонический словарь ``activity_event.actor_kind``.

    Значения — ровно те, что пишет код. До ADR-012 словарь был объявлен
    как ``orchestrator | human | routine | system`` (миграция 0012),
    а писались ещё ``agent``, ``cli`` и ``api``.
    """

    HUMAN = "human"
    AGENT = "agent"
    ORCHESTRATOR = "orchestrator"
    ROUTINE = "routine"
    SYSTEM = "system"
    #: Автора не назвали: известна только поверхность, через которую писали (ADO-163).
    CLI = "cli"
    API = "api"
    #: Автор назван не по формату ``<kind>:<id>``: человек это или агент — неизвестно.
    UNKNOWN = "unknown"


_KIND_BY_HEAD: Final = {
    "human": ActorKind.HUMAN,
    "system": ActorKind.SYSTEM,
    "mcp": ActorKind.SYSTEM,
    "cli": ActorKind.CLI,
    "api": ActorKind.API,
    "rest": ActorKind.API,
}


def actor_kind_for_author(author: str | None) -> ActorKind:
    """Вывести :class:`ActorKind` из строки-автора мутации.

    **Единственная** точка вывода на все четыре поверхности (ADR-012).
    До неё эвристика ``author.startswith("agent")`` была продублирована
    в одиннадцати местах в трёх несовместимых вариантах, из-за чего один
    и тот же оркестраторный прогон попадал в журнал то как ``orchestrator``,
    то как ``human``.

    Канонический формат ``author`` — ``<kind>:<id>`` (``human:dakh``,
    ``agent:claude-opus-5``, ``routine:doc_drift_daily``). Оркестраторный
    прогон исторически пишется через дефис — ``orchestrator-run-<name>``;
    резолвер понимает оба написания.

    Правила по убыванию приоритета:

    - ``orchestrator:*`` / ``orchestrator-run-*``  → ``orchestrator``
    - ``agent:*`` / ``agent-*`` / ``agent``        → ``agent``
    - ``routine:*`` / ``routine-*``                → ``routine``
    - ``human:*``, ``human``                       → ``human``
    - ``system``, ``mcp``, ``mcp:*``               → ``system``
    - ``cli``, ``cli:*`` / ``api``, ``api-*``, ``rest`` → ``cli`` / ``api``
    - пусто или строка не по формату               → ``unknown``

    ``human`` — только явно названный человек (ADO-163). ``cli`` — автор команд
    по умолчанию: запустить её мог и человек, и агент. Раньше и он, и всё
    незнакомое (``claude-opus-5``, ``kimi-m4``) считалось человеком, и правки
    агентов в журнале от человеческих не отличались.
    """
    if not author:
        return ActorKind.UNKNOWN

    head = author.split(":", 1)[0].strip().lower()
    # ``orchestrator-run-…`` / ``agent-steward`` — префикс через дефис.
    root = head.split("-", 1)[0]

    if root == "orchestrator":
        return ActorKind.ORCHESTRATOR
    if root == "agent":
        return ActorKind.AGENT
    if root == "routine":
        return ActorKind.ROUTINE
    return _KIND_BY_HEAD.get(head) or _KIND_BY_HEAD.get(root, ActorKind.UNKNOWN)


class HasRowId[RowIdT](Protocol):
    """Сущность, у которой номер строки появляется при сохранении."""

    @property
    def row_id(self) -> RowIdT | None: ...


def saved_row_id[RowIdT](entity: HasRowId[RowIdT]) -> RowIdT:
    """Номер строки сохранённой сущности; у несохранённой — ошибка, а не ``None`` дальше по коду.

    ``row_id`` объявлен как ``… | None``, потому что сущность создают до записи. После
    ``Repository.add``/``get`` номер есть всегда — это место и снимает ``None`` с типа.
    """
    if entity.row_id is None:
        raise ValueError(f"{type(entity).__name__} ещё не сохранена: row_id нет")
    return entity.row_id


@dataclass(slots=True)
class Project:
    slug: str
    title: str
    root_path: str
    row_id: ProjectId | None = None
    created: datetime | None = None
    updated: datetime | None = None
    config: JsonObject = field(default_factory=dict)


@dataclass(slots=True)
class Document:
    project_id: ProjectId
    doc_key: str
    path: str
    type: DocumentType
    status: DocumentStatus
    title: str
    row_id: int | None = None
    source_of_truth: bool = True
    sensitivity: Sensitivity = Sensitivity.INTERNAL
    owner: str | None = None
    preamble: str = ""
    frontmatter: dict[str, YamlValue] = field(default_factory=dict)
    # ADO-010/ADO-036: verbatim YAML frontmatter исходного файла (без ---),
    # был ли в теле `# H1`, и sha256 принятого файла — фиделность проекций.
    # NULL для DB-authored документов.
    frontmatter_raw: str | None = None
    title_in_body: bool | None = None
    content_sha256_head: str | None = None
    projection_hash: str | None = None
    # ADO-116: раздел дерева документации. None — документ не разложен и живёт
    # в Инбоксе; это валидное состояние, а не ошибка.
    node_id: int | None = None
    node_position: int | None = None
    created: datetime | None = None
    last_updated: datetime | None = None
    last_reviewed: datetime | None = None


@dataclass(slots=True)
class DocNode:
    """Раздел дерева документации (ADO-116).

    ``intent`` — проза о том, что в разделе должно лежать: её читают и человек,
    и агент-куратор, когда предлагает раскладку. ``expected_types`` —
    подсказка классификатору, а не ограничение: раздел не отвергает документ
    другого типа.
    """

    project_id: ProjectId
    node_key: str
    title: str
    position: int
    row_id: int | None = None
    #: Дробный ранг (RFC 29 §3.2, CLO-004); ``None`` — поставит ``ordering``.
    rank: str | None = None
    parent_id: int | None = None
    intent: str = ""
    expected_types: list[str] = field(default_factory=list)
    min_docs: int = 0
    is_inbox: bool = False


@dataclass(slots=True)
class Section:
    document_id: int
    anchor: str
    heading: str
    level: int
    position: int
    body: str
    content_hash: str
    row_id: int | None = None
    #: Дробный ранг (RFC 29 §3.2, CLO-004); ``None`` — поставит ``ordering``.
    rank: str | None = None


@dataclass(slots=True)
class Link:
    project_id: ProjectId
    from_section_id: int
    raw: str
    kind: LinkKind
    row_id: int | None = None
    to_doc_key: str | None = None
    to_task_id: str | None = None
    to_story_id: str | None = None
    to_adr_id: str | None = None
    resolved: bool = False
    last_checked: datetime | None = None
    broken_reason: str | None = None


@dataclass(slots=True)
class Plan:
    project_id: ProjectId
    scope: str
    row_id: int | None = None
    principle: str | None = None
    module_id: str | None = None
    parent_doc_id: int | None = None
    completed_log_id: int | None = None
    created: datetime | None = None
    last_updated: datetime | None = None
    #: ADO-243: явный префикс ID новых задач; None — вывод по задачам плана.
    id_prefix: str | None = None
    #: RFC 36 (ROAD-001): дробный ранг плана в очереди проекта; ставит ``ordering``.
    rank: str | None = None


@dataclass(slots=True)
class PlanSection:
    plan_id: int
    letter: str
    title: str
    slug: str
    position: int
    row_id: int | None = None
    #: Дробный ранг (RFC 29 §3.2, CLO-004); ``None`` — поставит ``ordering``.
    rank: str | None = None
    doc_id: int | None = None
    #: Модуль (``story_section``), чьи задачи собирает секция потокового плана (IDE-009).
    module_id: int | None = None


@dataclass(slots=True)
class Task:
    project_id: ProjectId
    task_id: str
    plan_id: int
    section_id: int
    title: str
    status: TaskStatus
    type: TaskType
    priority: Priority
    row_id: int | None = None
    description: str | None = None
    acceptance: str | None = None
    created: datetime | None = None
    last_updated: datetime | None = None
    completed_at: datetime | None = None
    completed_commit: str | None = None
    blocked_reason: str | None = None
    #: RFC 36 §3.2.3 (ROAD-009): трудозатраты, чел·ч; вес в очереди, не срок.
    estimate_person_hours: float | None = None


@dataclass(slots=True)
class StorySection:
    """Именованная группа историй проекта — продуктовый модуль.

    ``key`` — стабильный слаг, а не произвольная строка: он подставляется в путь
    роута анализа секции (`/stories/section/{key}/analyze`, один сегмент URL) и
    в ``id``/``hx-target`` htmx-фрагмента, который уходит в ``querySelector``.
    Поэтому допустимы только ``[a-z0-9-]`` — см. ``validate_section_key``.
    """

    project_id: ProjectId
    key: str
    title: str
    position: int
    row_id: int | None = None
    #: Дробный ранг (RFC 29 §3.2, CLO-004); ``None`` — поставит ``ordering``.
    rank: str | None = None
    #: Границы модуля (COR-030): за что отвечает и за что явно нет.
    responsibility: str | None = None
    out_of_scope: str | None = None
    spec_doc_id: int | None = None
    #: Ключ документа ``spec_doc_id`` — только чтение, заполняет репозиторий.
    spec_doc_key: str | None = None


@dataclass(slots=True)
class UserStory:
    project_id: ProjectId
    story_id: str
    narrative: str
    status: UserStoryStatus
    priority: Priority
    row_id: int | None = None
    created: datetime | None = None
    last_updated: datetime | None = None
    section_id: int | None = None


@dataclass(slots=True)
class StoryAcceptance:
    story_id: int
    position: int
    criterion: str
    met: bool = False
    row_id: int | None = None
    #: Дробный ранг (RFC 29 §3.2, CLO-004); ``None`` — поставит ``ordering``.
    rank: str | None = None
    #: DEBT-022: чем заменён (``<story_id>#<position>`` или ``<story_id>``);
    #: снятый критерий не входит в покрытие истории.
    superseded_by: str | None = None


@dataclass(slots=True)
class StoryLink:
    story_id: int
    to_kind: StoryLinkKind
    to_ref: str
    relation: StoryRelation
    row_id: int | None = None


@dataclass(slots=True)
class Scenario:
    """One authored test scenario — the intention half of [RFC 24 §9].

    Anchored on a document (``doc_key`` + ``section_anchor``) rather than on a
    module: the ``module`` table is empty in practice, while capability
    documents are the real grouping. ``module_id`` stays reserved for the day
    modules are registered.
    """

    project_id: ProjectId
    scenario_id: str
    title: str
    kind: ScenarioKind
    group_key: str
    preconditions: str
    expected: str
    author: str
    status: ScenarioStatus = ScenarioStatus.DRAFT
    provenance: ScenarioProvenance = ScenarioProvenance.MANUAL
    position: int = 0
    document_id: int | None = None
    doc_key: str | None = None
    section_anchor: str | None = None
    doc_content_hash: str | None = None
    module_id: int | None = None
    subject_ref: str | None = None
    notes: str | None = None
    #: Кто и какой текст подтвердил (COR-046); ``None`` — записи нет.
    confirmed_by: str | None = None
    confirmed_at: datetime | None = None
    confirmed_text: str | None = None
    row_id: int | None = None
    #: Дробный ранг (RFC 29 §3.2, CLO-004); ``None`` — поставит ``ordering``.
    rank: str | None = None
    created: datetime | None = None
    last_updated: datetime | None = None


@dataclass(slots=True)
class ScenarioStep:
    scenario_row_id: int
    position: int
    text: str
    row_id: int | None = None
    #: Дробный ранг (RFC 29 §3.2, CLO-004); ``None`` — поставит ``ordering``.
    rank: str | None = None


@dataclass(slots=True)
class ScenarioLink:
    scenario_row_id: int
    to_kind: ScenarioLinkKind
    to_ref: str
    relation: ScenarioRelation
    row_id: int | None = None


@dataclass(slots=True)
class OpenQuestion:
    """Нерешённый вопрос — сущность БД, в markdown не проецируется.

    Вопрос живёт отдельно от документов намеренно: у него есть статус,
    владелец и типизированные ссылки на документы, код и задачи, а проекция
    в документ смешала бы нерешённое с описанием системы.
    """

    project_id: ProjectId
    question_id: str
    title: str
    question: str
    author: str
    status: QuestionStatus = QuestionStatus.OPEN
    priority: Priority = Priority.MEDIUM
    context: str | None = None
    owner: str | None = None
    resolution: str | None = None
    resolved_by_adr: str | None = None
    resolved_at: datetime | None = None
    source_doc_key: str | None = None
    row_id: int | None = None
    created: datetime | None = None
    last_updated: datetime | None = None


@dataclass(slots=True)
class QuestionOption:
    question_row_id: int
    position: int
    title: str
    body: str | None = None
    chosen: bool = False
    row_id: int | None = None
    #: Дробный ранг (RFC 29 §3.2, CLO-004); ``None`` — поставит ``ordering``.
    rank: str | None = None


@dataclass(slots=True)
class QuestionLink:
    """Ссылка вопроса на цель; ``resolved``/``broken_reason`` пишет только verify."""

    question_row_id: int
    to_kind: QuestionLinkKind
    to_ref: str
    relation: QuestionRelation
    note: str | None = None
    resolved: bool | None = None
    broken_reason: str | None = None
    last_checked: datetime | None = None
    row_id: int | None = None


@dataclass(slots=True)
class Module:
    project_id: ProjectId
    module_id: str
    name: str
    status: ModuleStatus
    row_id: int | None = None
    spec_doc_id: int | None = None
    plan_id: int | None = None


@dataclass(slots=True)
class Revision:
    revision_id: str
    project_id: ProjectId
    entity_kind: EntityKind
    entity_id: int
    author: str
    diff: str
    row_id: int | None = None
    parent_revision_id: str | None = None
    at: datetime | None = None
    reason: str | None = None
    commit_sha: str | None = None
    run_id: str | None = None


class ToolCallTrace(TypedDict):
    """Вызванный инструмент в строке трассы."""

    name: str


@dataclass(slots=True)
class TraceCall:
    """One LLM round-trip — chat completion or embedding call (COD-063)."""

    model: str
    kind: str = "chat"
    task_id: int | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    duration_ms: int = 0
    tool_calls: list[ToolCallTrace] | None = None
    error: str | None = None
    ts: datetime | None = None
    row_id: int | None = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens


# --- Ассистент страницы (RFC 37 §12.2, §13.2) ---------------------------------

#: Автор реплик и событий ассистента; ``actor_kind_for_author`` даёт ``agent``.
ASSIST_AUTHOR: Final = "agent:assist"


class AssistTargetKind(StrEnum):
    QUESTION = "question"
    ADR = "adr"
    DOCUMENT = "document"
    SECTION = "section"
    TASK = "task"
    PLAN = "plan"
    STORY = "story"
    FINDING = "finding"
    CURATOR_ITEM = "curator_item"
    REVISION = "revision"
    PROJECT = "project"


class AssistSessionStatus(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    ABANDONED = "abandoned"


class AssistTurnStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"


class AssistStopped(StrEnum):
    ANSWERED = "answered"
    CLARIFY = "clarify"
    MAX_STEPS = "max_steps"
    BUDGET = "budget"
    ERROR = "error"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"


class AssistMode(StrEnum):
    DISCUSS = "discuss"
    GENERATE = "generate"
    CHECK = "check"


class AssistRequesterRole(StrEnum):
    """Кто начал ход: роль токена в проекте или ``local`` — вызов без привязки."""

    READER = "reader"
    RESPONDER = "responder"
    WRITER = "writer"
    ADMIN = "admin"
    LOCAL = "local"


class AssistMessageRole(StrEnum):
    USER = "user"
    AGENT = "agent"
    TOOL = "tool"


class AssistMessageKind(StrEnum):
    TEXT = "text"
    REPLY = "reply"
    CLARIFY = "clarify"
    EVIDENCE = "evidence"
    PROPOSAL = "proposal"
    REMARK = "remark"
    STEP = "step"
    ERROR = "error"
    SUMMARY = "summary"


class AssistAccessLevel(StrEnum):
    """Порядок силы: ``off < read < draft``."""

    OFF = "off"
    READ = "read"
    DRAFT = "draft"


#: Откуда элемент пакета контекста попал в ход.
type ContextSource = Literal["target", "lens", "attached"]
#: ``assist_message.payload_json``: форма зависит от ``kind`` реплики.
type AssistPayload = JsonObject | list[JsonValue]


class ContextChip(TypedDict):
    """Чип контекста в ``assist_session.context_json``: без тела."""

    ref: str | None
    source: ContextSource
    by: str
    excluded: bool
    # Чип предмета пишется без них: ход заполняет при первом пакете.
    revision: NotRequired[str | None]
    tokens: NotRequired[int]
    title: NotRequired[str | None]


@dataclass(slots=True)
class AssistPolicy:
    project_id: ProjectId
    access_level: AssistAccessLevel
    changed_by: str
    changed_at: datetime | None
    tokens_per_turn: int | None = None
    tokens_per_day: int | None = None
    tokens_per_member_day: int | None = None
    #: min(строка, потолок узла); заполняет ``assist_service.policy.policy_get``.
    effective_level: AssistAccessLevel | None = None


@dataclass(slots=True)
class AssistSession:
    row_id: int
    project_id: ProjectId
    session_id: str
    target_kind: AssistTargetKind
    target_ref: str
    lens: str
    status: AssistSessionStatus
    author: str
    title: str
    created_at: datetime
    updated_at: datetime
    target_uid: str | None = None
    summary: str | None = None
    context: list[ContextChip] = field(default_factory=list)
    tokens_in: int = 0
    tokens_out: int = 0
    closed_at: datetime | None = None


@dataclass(slots=True)
class AssistTurn:
    row_id: int
    session_id: int
    turn_no: int
    mode: AssistMode
    status: AssistTurnStatus
    requested_by: str
    spend_actor: str
    requester_role: AssistRequesterRole
    protocol: str
    created_at: datetime
    stopped: AssistStopped | None = None
    model: str | None = None
    lite_model: str | None = None
    steps: int = 0
    llm_calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    invalid_actions: int = 0
    repairs: int = 0
    cancel_requested: bool = False
    error_code: str | None = None
    error_detail: str | None = None
    run_id: str | None = None
    started_at: datetime | None = None
    heartbeat_at: datetime | None = None
    finished_at: datetime | None = None


@dataclass(slots=True)
class AssistMessage:
    row_id: int
    session_id: int
    seq: int
    role: AssistMessageRole
    kind: AssistMessageKind
    author: str
    body: str
    created_at: datetime
    turn_id: int | None = None
    payload: AssistPayload | None = None
