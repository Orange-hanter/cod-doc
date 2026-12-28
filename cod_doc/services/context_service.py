"""ContextService — assemble minimal-sufficient context for agents (COD-041..043).

Public API:
- context_get(session, project_id, target_kind, target_id, depth, token_budget, master_content)

Target kinds: document | task | plan | module | question | adr | story
Depth levels:  L0 (metadata only)
               L1 (L0 + body + direct relations)
               L2 (L1 + dependency chains + cross-document links)   — COD-042
               L3 (L2 + semantic hits from ChromaDB, graceful skip) — COD-043

``token_budget`` — обещание, а не пожелание (CUR-014). Весь текст пакета
идёт через ``_Budget``, поэтому ``meta.tokens_used <= token_budget``.
Исключение одно: минимальное ядро (``target_summary``) включается всегда,
и если оно само больше бюджета — цифра вылезает, а ``truncated`` встаёт.
Материал L2/L3, который не влезает целиком, не добавляется вовсе, а
``meta.effective_depth`` опускается до фактического уровня (``L1``/``L2``):
деградация видна вызывающему, а не молчит.

Связанные документы задачи (RFC 27 F11) — ``related.documents`` на L1+,
у каждого элемента поле ``why``, откуда он взялся:

- ``affects_file:<путь>`` — ``document.path`` совпал с затронутым файлом;
- ``affects_dir:<путь>`` — документ лежит внутри затронутой директории;
- ``module_spec:<module_id>`` — затронутый путь внутри кода модуля, берётся
  его ``spec_doc_id``;
- ``task_doc`` — документ, прикреплённый к задаче (``task_document``);
- ``adr:<relation>`` — ADR, связанный с задачей: через ``adr_task`` — её ``relation``
  (``implements``), через граф связей — тип ребра (``implemented_by``).

Сценарии истории (RFC 43 §3.3): ``core.criteria[k].scenarios`` — сценарии с
ребром ``verifies`` на критерий, ``related.scenarios`` — на саму историю.
У каждого ``kind``, ``status`` (намерение: ``draft``/``confirmed``) и
``evidence`` — пока всегда ``None``. Сценарии ``retired`` в пакет не идут.

Задачи и вопросы истории (COR-004) собирает ``story_context``: ``related.tasks``
со ``status``, ``type`` и ``blocked_by`` (незакрытые задачи, которых ждёт открытая),
``related.questions`` со ``status`` и ``resolution``, открытые и решённые;
``why`` вида ``task:implemented_by`` и ``question:about:task:<id>``.
``hints.open_questions`` истории — только её вопросы, без срочных по проекту.

L2 истории (COR-005) собирает ``story_trace`` по всем её задачам: ``related.adrs``
(``adr:via_task:<id>``), ``related.commits`` (``commit:<id>``, есть только на L2+) и
документы задач в ``related.documents`` (``doc:via_task:<id>``). Коммитов — не больше
``story_trace.MAX_COMMITS`` последних; при большем числе общее стоит в
``meta.related_total``, а ``meta.truncated`` не поднимается: больший бюджет не поможет.
``related.vision`` (COR-006, тоже только на L2+) — разделы и документы, из которых
история выведена (``derived_from``), с выдержкой до 600 символов. Сама связь видна и на
L1, в ``related.documents``, без выдержки.

Тексты открытых задач истории (COR-053) идут на L2 последними, после следа и семантики
L3, по одной задаче в порядке ``related.tasks``: ``description`` и ``acceptance`` не
вытесняют ADR, коммиты и видение и не опускают ``effective_depth``. Урезанная или не
вошедшая задача помечена ``texts_truncated``, полный текст — ``task_get``.

Связи с узлом макета (``design:<файл .pen>#<id узла>``, COR-008) — ``related.design``.
У истории там её макеты (``design:designed_in``) и макеты её критериев
(``design:designed_in:criterion:<ref>``) с ``note`` связи (COR-009).

Связи истории, вопроса и ADR числом не ограничены, только бюджетом (COR-045).
Урезанный слот назван в ``meta.related_total`` с общим числом связей, а
``meta.truncated`` поднят. Задачи в нём отсортированы открытыми вперёд.

Соседи задачи по секции плана отсортированы по приоритету (critical
первыми), затем по ``task_id``: повторный вызов даёт тот же список.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, Literal

from sqlalchemy import or_, select

from cod_doc.domain.entities import (
    ContextDepth,
    ContextTargetKind,
    QuestionLinkKind,
    ScenarioStatus,
    TaskStatus,
    equivalent_task_statuses,
)
from cod_doc.domain.json_types import without_enums
from cod_doc.domain.relations import EntityRef, RefKind
from cod_doc.infra import ordering
from cod_doc.infra.models import (
    ADRModel,
    ADRTaskModel,
    AffectedFileModel,
    DocumentModel,
    LinkModel,
    ModuleCodeModel,
    ModuleModel,
    PlanModel,
    ProjectModel,
    ScenarioModel,
    SectionModel,
    StoryLinkModel,
    StorySectionModel,
    TaskDocumentModel,
    TaskModel,
    UserStoryModel,
)
from cod_doc.services import (
    adr_service,
    doc_privacy,
    llm_privacy,
    project_root,
    question_service,
    relation_service,
    story_context,
    story_service,
    story_trace,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.core.reindex import SearchHit
    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.context_types import (
        ContextCore,
        ContextHints,
        ContextPayload,
        ContextRelated,
        CriterionCard,
        DesignCard,
        OpenQuestionHint,
        PlanProgress,
        QuestionRelationCard,
        RelatedEntry,
        RelatedSlot,
        RelationCard,
        ScenarioCard,
        SectionExcerpt,
        StoryModuleHead,
        StoryTaskRelationCard,
        TargetSummary,
        TaskModuleHead,
    )

_CHARS_PER_TOKEN = 4  # rough approximation
_MASTER_EXCERPT_CHARS = 1200
_SECTION_EXCERPT_CHARS = 600
_MAX_RELATED_TASKS = 10
_MAX_RELATED_DOCS = 10

#: «Открытая задача» — весь класс эквивалентности обоих бакетов.
#:
#: Раньше здесь стояли ровно две строки, `pending` и `in-progress`, то есть
#: половина класса: задача в каноническом `todo` или `in_progress` не
#: попадала в L1-пакет вовсе. После бэкфилла ADO-156 (миграция 0037) это
#: была бы уже не половина, а весь ответ — `context_get` отдавал бы ноль
#: связанных задач.
_OPEN_TASK_STATUSES: frozenset[str] = equivalent_task_statuses(
    TaskStatus.TODO
) | equivalent_task_statuses(TaskStatus.IN_PROGRESS_NEW)
_MAX_STORIES = 3
_MAX_CHAIN_DEPTH_TASKS = 5
_MAX_CROSS_DOC_LINKS = 5
_MAX_SEMANTIC_HITS = 5
#: Начало заголовка или текста истории: столько уходит эмбеддеру как запрос.
_SEMANTIC_QUERY_CHARS = 200
_VALID_DEPTHS = tuple(depth.value for depth in ContextDepth)
_ADR_FIELD_CHARS = 1500
#: Поля текстов задачи без самих текстов: ``None``, ``None`` и ``False``.
_TEXTS_MARK_COST = len(f"{None}{None}{False}")
#: Цели без собственного L2-материала: L2/L3 для них честно деградирует до L1.
_NO_L2_KINDS = frozenset({"question", "adr"})
_RELATED_SLOT: Final[dict[RefKind, RelatedSlot]] = {
    RefKind.DOCUMENT: "documents",
    RefKind.SECTION: "documents",
    RefKind.TASK: "tasks",
    RefKind.STORY: "stories",
    RefKind.ADR: "adrs",
    RefKind.QUESTION: "questions",
    RefKind.SCENARIO: "scenarios",
    RefKind.CODE: "code",
    RefKind.URL: "code",
    RefKind.DESIGN: "design",
}
_NEW_SLOTS: Final[tuple[RelatedSlot, ...]] = (
    "adrs",
    "questions",
    "scenarios",
    "code",
    "design",
)


def _excerpt(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "…"


def _entries_cost(entries: Iterable[Mapping[str, object]]) -> int:
    """Цена списка записей в символах — по значениям, как они уедут в JSON."""
    return sum(len(str(without_enums(value))) for entry in entries for value in entry.values())


# ---------------------------------------------------------------------------
# Бюджет пакета (CUR-014)
# ---------------------------------------------------------------------------


class _Budget:
    """Символьный счётчик пакета контекста.

    Три операции, по способу траты:

    - ``take(text, cap, share=…)`` — обрезать текст под остаток и списать;
      ``None`` — места нет вовсе. ``cap`` — политика выдержки вызывающего,
      ``share`` — выделенная тексту часть бюджета;
    - ``afford(chars)`` — списать неделимую порцию, только если влезает;
    - ``charge(chars)`` — списать безусловно; так проходит минимальное ядро
      пакета, которое включается даже когда одно больше бюджета.

    ``truncated`` поднимается, когда материал урезан или отброшен **из-за
    бюджета** (остатка или ``share``). Политика выдержки (``cap``:
    ``_SECTION_EXCERPT_CHARS`` и подобные) флаг не трогает: агенту незачем просить бюджет побольше там, где
    больше и не дадут.
    """

    def __init__(self, limit_chars: int, clean: Callable[[str], str] | None = None) -> None:
        self.clean = clean
        self.limit = max(0, limit_chars)
        self.used = 0
        self.truncated = False

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def charge(self, chars: int) -> None:
        self.used += chars
        if self.used > self.limit:
            self.truncated = True

    def afford(self, chars: int) -> bool:
        if chars > self.remaining:
            self.truncated = True
            return False
        self.used += chars
        return True

    def take(self, text: str, cap: int | None = None, *, share: int | None = None) -> str | None:
        room = self.remaining if share is None else min(share, self.remaining)
        if room <= 0:
            self.truncated = True
            return None
        if self.clean is not None and len(text) > (room if cap is None else min(cap, room)):
            text = self.clean(text)
        wanted = len(text) if cap is None else min(cap, len(text))
        if wanted > room:
            self.truncated = True
        excerpt = _excerpt(text, min(wanted, room))
        self.used += len(excerpt)
        return excerpt


def _affordable[E: Mapping[str, object]](entries: Sequence[E], budget: _Budget) -> list[E]:
    """Оставить префикс списка, который влезает в остаток бюджета."""
    kept: list[E] = []
    for entry in entries:
        if not budget.afford(_entries_cost((entry,))):
            break
        kept.append(entry)
    return kept


def _take_bodies(budget: _Budget, bodies: Sequence[tuple[str, str | None]]) -> dict[str, str]:
    """Разложить длинные тела (description/acceptance) по остатку бюджета.

    Равная доля каждому, неиспользованный остаток переходит следующему;
    короткие идут первыми. Пока весь материал влезает, никто не урезан
    (короткое тело не длиннее половины суммы), а при переполнении
    ``description`` не съедает бюджет целиком, оставив ``acceptance`` пустым.
    Порядок ключей в ответе — объявленный, не отсортированный.
    """
    pending = [(key, text) for key, text in bodies if text]
    taken: dict[str, str] = {}
    for index, (key, text) in enumerate(sorted(pending, key=lambda item: len(item[1]))):
        share = budget.remaining // (len(pending) - index)
        excerpt = budget.take(text, share=share)
        if excerpt is None:
            break
        taken[key] = excerpt
    return {key: taken[key] for key, _ in bodies if key in taken}


def _section_excerpts(
    sections: Sequence[SectionModel],
    budget: _Budget,
) -> list[SectionExcerpt]:
    """Выдержки из секций документа под бюджет; обрыв — как только место кончилось."""
    excerpts: list[SectionExcerpt] = []
    for sec in sections:
        body_excerpt = budget.take(sec.body, _SECTION_EXCERPT_CHARS)
        if body_excerpt is None:
            break
        excerpts.append({"anchor": sec.anchor, "heading": sec.heading, "excerpt": body_excerpt})
    return excerpts


def _hint(hints: ContextHints, line: str, budget: _Budget) -> None:
    """Добавить подсказку, если она влезает в бюджет."""
    if budget.afford(len(line)):
        hints["next_best_reads"].append(line)


# ---------------------------------------------------------------------------
# Собранный пакет
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _Packet:
    """L0/L1-пакет плюс отложенный до проверки бюджета L2-материал."""

    target_summary: TargetSummary
    core: ContextCore
    related: ContextRelated
    hints: ContextHints
    semantic_query: str = ""
    #: Добавляется к слотам ``related`` целиком или не добавляется вовсе.
    l2: dict[RelatedSlot, list[RelatedEntry]] | None = None
    #: Итоги слотов L2, урезанных потолком; уходят в ``related_total`` вместе с ``l2``.
    l2_total: dict[RelatedSlot, int] = field(default_factory=dict)
    #: Открытые задачи истории из ``related.tasks`` и их тексты: L2, вне правила «целиком».
    task_texts: list[tuple[StoryTaskRelationCard, story_context.TaskTexts]] = field(
        default_factory=list
    )
    #: Сколько связей в слоте всего — только для урезанных слотов (COR-045).
    related_total: dict[RelatedSlot, int] = field(default_factory=dict)

    def put_related(self, slot: RelatedSlot, entries: list[RelatedEntry], budget: _Budget) -> None:
        """Положить в слот префикс, что влез в бюджет; об урезании сказать общим числом."""
        kept = _affordable(entries, budget)
        self.related[slot] = kept
        if len(kept) < len(entries):
            self.related_total[slot] = len(entries)

    @classmethod
    def start(
        cls,
        budget: _Budget,
        target_summary: TargetSummary,
        semantic_query: str,
    ) -> _Packet:
        """Открыть пакет: ``target_summary`` — минимальное ядро, списывается всегда."""
        budget.charge(_entries_cost((target_summary,)))
        return cls(
            target_summary=target_summary,
            core={},
            related={"documents": [], "tasks": [], "stories": [], "dependencies": []},
            hints={"next_best_reads": [], "open_questions": []},
            semantic_query=semantic_query,
        )


def _stories_for_target(
    session: Session, project_id: ProjectId, to_kind: str, to_ref: str, budget: _Budget
) -> list[RelatedEntry]:
    """Return up to _MAX_STORIES user stories linked to a target."""
    stmt = (
        select(UserStoryModel)
        .join(StoryLinkModel, StoryLinkModel.story_id == UserStoryModel.row_id)
        .where(
            UserStoryModel.project_id == project_id,
            StoryLinkModel.to_kind == to_kind,
            StoryLinkModel.to_ref == to_ref,
        )
        .limit(_MAX_STORIES)
    )
    rows = session.execute(stmt).scalars().all()
    roles = story_service.role_labels(session, project_id=project_id, stories=rows)
    entries: list[RelatedEntry] = [
        {"story_id": r.story_id, **roles[r.story_id], "why": "linked"} for r in rows
    ]
    return _affordable(entries, budget)


def _normalize_repo_path(raw: str, root: str) -> str | None:
    """Привести путь к относительному от корня проекта, без ``./`` и краевых ``/``.

    Абсолютный путь внутри ``root`` становится относительным; абсолютный
    путь вне корня — ``None``: он не может совпасть ни с одним документом.
    Путь, равный корню целиком, тоже ``None`` — он «затрагивает» всё.
    """
    path = raw.strip()
    root = root.rstrip("/")
    if path.startswith("/"):
        if not root or not (path == root or path.startswith(root + "/")):
            return None
        path = path[len(root) :]
    while path.startswith("./"):
        path = path[2:]
    path = path.strip("/")
    return path or None


def _is_under(path: str, directory: str) -> bool:
    """``path`` лежит внутри ``directory`` — по границе сегмента, не голым префиксом."""
    return path.startswith(directory + "/")


def _related_documents_for_task(
    session: Session, project_id: ProjectId, task: TaskModel, budget: _Budget
) -> list[RelatedEntry]:
    """Документы, связанные с задачей, для ``related["documents"]`` (RFC 27 F11).

    Источники по убыванию силы связи; каждый — один запрос, без N+1:

    1. ``affected_file`` задачи. Пути нормализуются (``_normalize_repo_path``).
       Документ с ``document.path`` ровно по затронутому пути —
       ``why="affects_file:<путь>"``; документ внутри затронутой директории
       (граница сегмента: ``docs/api`` не захватывает ``docs/apix``) —
       ``why="affects_dir:<путь>"``, при вложенных директориях — по самой
       глубокой.
    2. Модули проекта: путь из ``module_code`` равен затронутому или является
       его директорией-предком — документ ``module.spec_doc_id``,
       ``why="module_spec:<module_id>"``.
    3. ``task_document`` задачи — ``why="task_doc"``.
    4. ADR того же проекта — ``why="adr:<relation>"``: сначала ``adr_task``, затем
       рёбра графа RFC 39 (WRK-015), где ``<relation>`` — тип ребра.

    Дубли снимаются по идентичности (``doc_key`` / ``key`` / ``adr_id``):
    побеждает первый ``why`` в порядке источников. Внутри источника порядок
    по ключу, поэтому результат детерминирован. Потолок — ``_MAX_RELATED_DOCS``,
    дальше список режется под бюджет, как соседи. Только чтение.
    """
    entries: list[RelatedEntry] = []
    seen: set[tuple[str, str]] = set()

    def _add(kind: str, ident: str, entry: RelatedEntry) -> None:
        if (kind, ident) in seen:
            return
        seen.add((kind, ident))
        entries.append(entry)

    root = session.execute(
        select(ProjectModel.root_path).where(ProjectModel.row_id == project_id)
    ).scalar_one_or_none()
    raw_paths = (
        session.execute(
            select(AffectedFileModel.path).where(AffectedFileModel.task_id == task.row_id)
        )
        .scalars()
        .all()
    )
    affected = sorted(
        {p for raw in raw_paths if (p := _normalize_repo_path(raw, root or "")) is not None}
    )

    if affected:
        # 1. affects_file / affects_dir
        doc_rows = (
            session.execute(
                select(DocumentModel)
                .where(
                    DocumentModel.project_id == project_id,
                    or_(
                        DocumentModel.path.in_(affected),
                        *(
                            DocumentModel.path.startswith(p + "/", autoescape=True)
                            for p in affected
                        ),
                    ),
                )
                .order_by(DocumentModel.doc_key)
            )
            .scalars()
            .all()
        )
        file_hits = [(d, d.path) for d in doc_rows if d.path in affected]
        dir_hits = [
            (d, max((p for p in affected if _is_under(d.path, p)), key=len))
            for d in doc_rows
            if any(_is_under(d.path, p) for p in affected)
        ]
        for why_kind, hits in (("affects_file", file_hits), ("affects_dir", dir_hits)):
            for doc, path in hits:
                _add(
                    "document",
                    doc.doc_key,
                    {
                        "kind": "document",
                        "doc_key": doc.doc_key,
                        "path": doc.path,
                        "title": doc.title,
                        "why": f"{why_kind}:{path}",
                    },
                )

        # 2. module_spec
        module_rows = session.execute(
            select(ModuleCodeModel.path, ModuleModel.module_id, DocumentModel)
            .join(ModuleModel, ModuleModel.row_id == ModuleCodeModel.module_id)
            .join(DocumentModel, DocumentModel.row_id == ModuleModel.spec_doc_id)
            .where(ModuleModel.project_id == project_id)
            .order_by(DocumentModel.doc_key, ModuleModel.module_id)
        ).all()
        for code_path, module_id, doc in module_rows:
            module_path = _normalize_repo_path(code_path, root or "")
            if module_path is None:
                continue
            if any(p == module_path or _is_under(p, module_path) for p in affected):
                _add(
                    "document",
                    doc.doc_key,
                    {
                        "kind": "document",
                        "doc_key": doc.doc_key,
                        "path": doc.path,
                        "title": doc.title,
                        "why": f"module_spec:{module_id}",
                    },
                )

    # 3. task_doc
    task_docs = session.execute(
        select(TaskDocumentModel.key, TaskDocumentModel.title)
        .where(TaskDocumentModel.task_id == task.row_id)
        .order_by(TaskDocumentModel.key)
    ).all()
    for key, title in task_docs:
        _add("task_doc", key, {"kind": "task_doc", "key": key, "title": title, "why": "task_doc"})

    # 4. adr
    adr_rows = session.execute(
        select(ADRModel, ADRTaskModel.relation)
        .join(ADRTaskModel, ADRTaskModel.adr_row_id == ADRModel.row_id)
        .where(ADRTaskModel.task_id == task.task_id, ADRModel.project_id == project_id)
        .order_by(ADRModel.adr_id, ADRTaskModel.relation)
    ).all()
    graph = dict(
        reversed(
            relation_service.neighbours(
                session,
                project_id=project_id,
                refs=[EntityRef(RefKind.TASK, task.task_id)],
                kind=RefKind.ADR,
            )
        )
    )
    graph_adrs = session.scalars(
        select(ADRModel)
        .where(ADRModel.project_id == project_id, ADRModel.adr_id.in_(graph))
        .order_by(ADRModel.adr_id)
    )
    linked = [(adr, str(relation)) for adr, relation in adr_rows]
    linked += [(adr, graph[adr.adr_id]) for adr in graph_adrs]
    for adr, relation in linked:
        _add(
            "adr",
            adr.adr_id,
            {
                "kind": "adr",
                "adr_id": adr.adr_id,
                "title": adr.title,
                "status": adr.status,
                "why": f"adr:{relation}",
            },
        )

    return _affordable(entries[:_MAX_RELATED_DOCS], budget)


def _open_tasks_for_plan(session: Session, plan_id: int, budget: _Budget) -> list[RelatedEntry]:
    """Return pending + in_progress tasks for a plan (priority-ordered, capped)."""
    from cod_doc.infra.sql_helpers import priority_sql_order

    stmt = (
        select(TaskModel)
        .where(
            TaskModel.plan_id == plan_id,
            TaskModel.status.in_(_OPEN_TASK_STATUSES),
        )
        .order_by(priority_sql_order(TaskModel.priority), TaskModel.task_id)
        .limit(_MAX_RELATED_TASKS)
    )
    rows = session.execute(stmt).scalars().all()
    entries: list[RelatedEntry] = [
        {"task_id": r.task_id, "title": r.title, "status": r.status, "why": "open"} for r in rows
    ]
    return _affordable(entries, budget)


def _plan_progress(session: Session, plan_id: int) -> PlanProgress:
    """Return {done, total} counts for a plan."""
    all_tasks = (
        session.execute(select(TaskModel.status).where(TaskModel.plan_id == plan_id))
        .scalars()
        .all()
    )
    done = sum(1 for s in all_tasks if s == TaskStatus.DONE.value)
    return {"done": done, "total": len(all_tasks)}


# ---------------------------------------------------------------------------
# Target resolvers
# ---------------------------------------------------------------------------


def _resolve_document(
    session: Session, project_id: ProjectId, doc_key: str
) -> DocumentModel | None:
    stmt = select(DocumentModel).where(
        DocumentModel.project_id == project_id,
        DocumentModel.doc_key == doc_key,
    )
    return session.execute(stmt).scalar_one_or_none()


def _resolve_task(session: Session, project_id: ProjectId, task_id: str) -> TaskModel | None:
    stmt = select(TaskModel).where(
        TaskModel.project_id == project_id,
        TaskModel.task_id == task_id,
    )
    return session.execute(stmt).scalar_one_or_none()


def _resolve_plan(session: Session, project_id: ProjectId, scope: str) -> PlanModel | None:
    stmt = select(PlanModel).where(
        PlanModel.project_id == project_id,
        PlanModel.scope == scope,
    )
    return session.execute(stmt).scalar_one_or_none()


def _resolve_module(session: Session, project_id: ProjectId, module_id: str) -> ModuleModel | None:
    stmt = select(ModuleModel).where(
        ModuleModel.project_id == project_id,
        ModuleModel.module_id == module_id,
    )
    return session.execute(stmt).scalar_one_or_none()


# ---------------------------------------------------------------------------
# Assemblers per target kind
# ---------------------------------------------------------------------------


def _build_document_context(
    session: Session,
    project_id: ProjectId,
    doc: DocumentModel,
    depth: str,
    budget: _Budget,
) -> _Packet:
    packet = _Packet.start(
        budget,
        {
            "title": doc.title,
            "type": doc.type,
            "status": doc.status,
            "owner": doc.owner,
            "sensitivity": doc.sensitivity,
            "path": doc.path,
        },
        doc.title,
    )

    if depth == "L0":
        return packet

    # L1: pull sections
    sections_stmt = (
        select(SectionModel)
        .where(SectionModel.document_id == doc.row_id)
        .order_by(*ordering.order_by(SectionModel))
    )
    sections_rows = session.execute(sections_stmt).scalars().all()
    packet.core["sections"] = _section_excerpts(sections_rows, budget)

    # L1: related tasks via plan that owns this doc (via parent_doc_id)
    plan_stmt = select(PlanModel).where(
        PlanModel.project_id == project_id,
        PlanModel.parent_doc_id == doc.row_id,
    )
    plan = session.execute(plan_stmt).scalar_one_or_none()
    if plan:
        packet.related["tasks"] = _open_tasks_for_plan(session, plan.row_id, budget)
        progress = _plan_progress(session, plan.row_id)
        packet.hints["plan_progress"] = progress
        if progress["total"] > 0:
            pct = int(100 * progress["done"] / progress["total"])
            _hint(
                packet.hints,
                f"Plan '{plan.scope}': {progress['done']}/{progress['total']} done ({pct}%)",
                budget,
            )

    # L1: linked stories
    packet.related["stories"] = _stories_for_target(
        session, project_id, "document", doc.doc_key, budget
    )

    return packet


def _build_task_context(
    session: Session,
    project_id: ProjectId,
    task: TaskModel,
    depth: str,
    budget: _Budget,
) -> _Packet:
    packet = _Packet.start(
        budget,
        {
            "title": task.title,
            "status": task.status,
            "type": task.type,
            "priority": task.priority,
            "task_id": task.task_id,
        },
        task.title,
    )

    if depth == "L0":
        # RFC 27 F11: связанные документы задачи — материал L1+, на L0 ключа нет.
        del packet.related["documents"]
        return packet

    from cod_doc.infra.sql_helpers import priority_sql_order

    # L1: task description + acceptance — под бюджет, а не поверх него.
    bodies = _take_bodies(
        budget, (("description", task.description), ("acceptance", task.acceptance))
    )
    if "description" in bodies:
        packet.core["description"] = bodies["description"]
    if "acceptance" in bodies:
        packet.core["acceptance"] = bodies["acceptance"]
    if (module := task.section.module) is not None:
        head: TaskModuleHead = {"key": module.key, "title": module.title}
        if budget.afford(_entries_cost((head,))):
            packet.core["module"] = head

    # L1: sibling tasks in the same plan section (context)
    if task.plan_id and budget.remaining:
        sibling_stmt = (
            select(TaskModel)
            .where(
                TaskModel.plan_id == task.plan_id,
                TaskModel.section_id == task.section_id,
                TaskModel.task_id != task.task_id,
                TaskModel.status.in_(_OPEN_TASK_STATUSES),
            )
            .order_by(priority_sql_order(TaskModel.priority), TaskModel.task_id)
            .limit(5)
        )
        siblings = session.execute(sibling_stmt).scalars().all()
        packet.related["tasks"] = _affordable(
            [
                {"task_id": s.task_id, "title": s.title, "status": s.status, "why": "sibling"}
                for s in siblings
            ],
            budget,
        )

    # L1: документы, связанные с задачей (RFC 27 F11)
    packet.related["documents"] = _related_documents_for_task(session, project_id, task, budget)

    # L1: stories linked to this task
    packet.related["stories"] = _stories_for_target(
        session, project_id, "task", task.task_id, budget
    )

    return packet


def _build_plan_context(
    session: Session,
    project_id: ProjectId,
    plan: PlanModel,
    depth: str,
    budget: _Budget,
) -> _Packet:
    progress = _plan_progress(session, plan.row_id)
    packet = _Packet.start(
        budget,
        {
            "scope": plan.scope,
            "module_id": plan.module_id,
            "done": progress["done"],
            "total": progress["total"],
        },
        plan.scope,
    )
    packet.core["plan_progress"] = progress

    if depth == "L0":
        return packet

    # L1: open tasks
    packet.related["tasks"] = _open_tasks_for_plan(session, plan.row_id, budget)

    if progress["total"] > 0:
        pct = int(100 * progress["done"] / progress["total"])
        _hint(
            packet.hints,
            f"{progress['done']}/{progress['total']} tasks done ({pct}%)",
            budget,
        )

    return packet


def _build_module_context(
    session: Session,
    project_id: ProjectId,
    module: ModuleModel,
    depth: str,
    budget: _Budget,
) -> _Packet:
    packet = _Packet.start(
        budget,
        {
            "module_id": module.module_id,
            "name": module.name,
            "status": module.status,
        },
        module.name,
    )

    if depth == "L0":
        return packet

    # L1: plan progress
    if module.plan_id:
        packet.core["plan_progress"] = _plan_progress(session, module.plan_id)
        packet.related["tasks"] = _open_tasks_for_plan(session, module.plan_id, budget)

    # L1: spec doc sections
    if module.spec_doc_id:
        spec_stmt = (
            select(SectionModel)
            .where(SectionModel.document_id == module.spec_doc_id)
            .order_by(*ordering.order_by(SectionModel))
            .limit(5)
        )
        spec_sections = session.execute(spec_stmt).scalars().all()
        packet.core["spec_sections"] = _section_excerpts(spec_sections, budget)

    # L1: stories
    packet.related["stories"] = _stories_for_target(
        session, project_id, "module", module.module_id, budget
    )

    return packet


# ---------------------------------------------------------------------------
# Assemblers: question | adr | story (RFC 37 §11.2) — связи из relation_service
# ---------------------------------------------------------------------------


def _live_scenarios(
    session: Session, project_id: ProjectId, views: Iterable[relation_service.RelationView]
) -> dict[str, ScenarioCard]:
    """Карточки сценариев из связей, ``scenario_id`` → поля; ``retired`` пропущены."""
    keys = {v.other.key for v in views if v.other and v.other.kind is RefKind.SCENARIO}
    if not keys:
        return {}
    rows = session.execute(
        select(
            ScenarioModel.scenario_id,
            ScenarioModel.title,
            ScenarioModel.kind,
            ScenarioModel.status,
        ).where(
            ScenarioModel.project_id == project_id,
            ScenarioModel.scenario_id.in_(keys),
            ScenarioModel.status != ScenarioStatus.RETIRED.value,
        )
    )
    return {
        sid: {"scenario_id": sid, "title": title, "kind": kind, "status": status, "evidence": None}
        for sid, title, kind, status in rows
    }


def _criteria_with_scenarios(
    session: Session, project_id: ProjectId, story: UserStoryModel, budget: _Budget
) -> tuple[list[CriterionCard], dict[int, list[relation_service.RelationView]]]:
    """Критерии истории со сценариями, что их проверяют, и связи критериев по позиции.

    Бюджет сперва получает текст всех критериев, сценарии — остаток: критерий
    без сценария полезен, сценарий без текста критерия — нет. Макеты критериев из этих
    же связей собирает ``story_context.story_design``.
    """
    every: list[CriterionCard] = [
        {"position": a.position, "text": a.criterion, "met": a.met} for a in story.acceptance
    ]
    criteria = _affordable(every, budget)
    views = {
        c["position"]: relation_service.relations(
            session,
            project_id=project_id,
            ref=f"criterion:{story.story_id}#{c['position']}",
            types=["verifies", "designed_in"],
            include_derived=False,
        )
        for c in criteria
    }
    live = _live_scenarios(session, project_id, (v for vs in views.values() for v in vs))
    for c in criteria:
        own = sorted({v.other.key for v in views[c["position"]] if v.other} & live.keys())
        c["scenarios"] = _affordable([live[sid] for sid in own], budget)
    return criteria, views


def _direct_relations(
    session: Session, project_id: ProjectId, ref: str
) -> list[relation_service.RelationView]:
    """Прямые связи сущности (только чтение графа RFC 39); неизвестный адрес — пусто."""
    try:
        return relation_service.relations(session, project_id=project_id, ref=ref, direction="both")
    except relation_service.RelationError:
        return []


def _related_task_order(entry: RelatedEntry) -> tuple[bool, bool, int, str]:
    """``story_context.task_order`` по карточке задачи из слота ``related.tasks``."""
    return story_context.task_order(dict(entry))


def _relations_into(
    packet: _Packet,
    session: Session,
    project_id: ProjectId,
    views: Sequence[relation_service.RelationView],
    budget: _Budget,
    *,
    own: Mapping[RelatedSlot, list[RelatedEntry]] | None = None,
) -> None:
    """Прямые связи по слотам ``related``; слоты ``own`` вызывающий собрал и упорядочил сам."""
    live = _live_scenarios(session, project_id, views)
    cards = story_context.task_cards(
        session,
        project_id,
        {v.other.key for v in views if v.other and v.other.kind is RefKind.TASK},
    )
    own = own or {}
    slots: dict[RelatedSlot, list[RelatedEntry]] = {}
    for view in views:
        if view.other is None:  # коммит: не сущность
            continue
        slot = _RELATED_SLOT.get(view.other.kind)
        if slot is None or slot in own:
            continue
        base: RelationCard = {
            "ref": view.other_ref,
            "title": view.other_title,
            "why": view.label,
            "resolved": view.resolved,
        }
        entry: RelatedEntry = base
        if view.other.kind is RefKind.SCENARIO:
            sid = view.other.key
            if view.resolved and sid not in live:  # retired
                continue
            card = live.get(sid)
            # Оборванная ссылка держит ту же форму записи, значения — None.
            entry = {
                "ref": view.other_ref,
                "title": card["title"] if card else view.other_title,
                "why": view.label,
                "resolved": view.resolved,
                "scenario_id": sid,
                "kind": card["kind"] if card else None,
                "status": card["status"] if card else None,
                "evidence": None,
            }
        elif view.other.kind is RefKind.TASK:
            found = cards[view.other.key]
            entry = {
                **base,
                "task_id": found["task_id"],
                "status": found["status"],
                "type": found["type"],
                "priority": found["priority"],
            }
        slots.setdefault(slot, []).append(entry)
    if "tasks" in slots:
        slots["tasks"].sort(key=_related_task_order)
    slots |= own
    # Короткие слоты первыми: длинный список не вытесняет остальные, урезан он сам.
    for slot in sorted(slots, key=lambda s: _entries_cost(slots[s])):
        packet.put_related(slot, slots[slot], budget)


def _start_new_packet(budget: _Budget, summary: TargetSummary, query: str) -> _Packet:
    packet = _Packet.start(budget, summary, query)
    for slot in _NEW_SLOTS:
        packet.related[slot] = []
    return packet


def _build_question_context(
    session: Session, project_id: ProjectId, qid: str, depth: str, budget: _Budget
) -> _Packet:
    q = question_service.get(session, project_id, qid)
    if q is None or q.row_id is None:
        raise ValueError(f"Question not found: {qid!r}")
    packet = _start_new_packet(
        budget,
        {
            "question_id": q.question_id,
            "title": q.title,
            "status": q.status.value,
            "owner": q.owner,
        },
        q.title,
    )
    if depth == "L0":
        return packet
    if q.question and (taken := budget.take(q.question)) is not None:
        packet.core["question"] = taken
    if q.context and (taken := budget.take(q.context)) is not None:
        packet.core["context"] = taken
    packet.core["options"] = _affordable(
        [
            {"label": o.title, "body": o.body or "", "chosen": o.chosen}
            for o in question_service.list_options(session, q.row_id)
        ],
        budget,
    )
    if q.resolution and (taken := budget.take(q.resolution)) is not None:
        packet.core["answer"] = taken
    views = _direct_relations(session, project_id, f"question:{q.question_id}")
    _relations_into(packet, session, project_id, views, budget)
    return packet


def _build_adr_context(
    session: Session, project_id: ProjectId, adr_id: str, depth: str, budget: _Budget
) -> _Packet:
    adr = adr_service.get(session, project_id, adr_id)
    if adr is None:
        raise ValueError(f"ADR not found: {adr_id!r}")
    packet = _start_new_packet(
        budget,
        {
            "adr_id": adr.adr_id,
            "title": adr.title,
            "status": adr.status,
            "decided_at": adr.decided_at.isoformat() if adr.decided_at else None,
            "topic": adr_service.topic_name(session, adr),
        },
        adr.title,
    )
    if depth == "L0":
        return packet
    fields: tuple[
        tuple[Literal["context", "decision", "alternatives", "consequences"], str | None], ...
    ]
    fields = (
        ("context", adr.context),
        ("decision", adr.decision),
        ("alternatives", adr.alternatives),
        ("consequences", adr.consequences),
    )
    for key, text in fields:
        if text and (taken := budget.take(text, _ADR_FIELD_CHARS)) is not None:
            packet.core[key] = taken
    views = _direct_relations(session, project_id, f"adr:{adr.adr_id}")
    _relations_into(packet, session, project_id, views, budget)
    return packet


def _build_story_context(
    session: Session,
    project_id: ProjectId,
    story_id: str,
    depth: str,
    budget: _Budget,
    *,
    wants_l2: bool = False,
) -> _Packet:
    story = session.execute(
        select(UserStoryModel).where(
            UserStoryModel.project_id == project_id, UserStoryModel.story_id == story_id
        )
    ).scalar_one_or_none()
    if story is None:
        raise ValueError(f"Story not found: {story_id!r}")
    section = (
        session.get(StorySectionModel, story.section_id) if story.section_id is not None else None
    )
    roles = story_service.role_labels(session, project_id=project_id, stories=[story])
    packet = _start_new_packet(
        budget,
        {
            "story_id": story.story_id,
            **roles[story.story_id],
            "status": story.status,
            "priority": story.priority,
            "section": section.key if section else None,
        },
        story.narrative,
    )
    if depth == "L0":
        return packet
    if (taken := budget.take(story.narrative)) is not None:
        packet.core["narrative"] = taken
    if section is not None:
        spec_doc_key = section.spec_doc.doc_key if section.spec_doc else None
        module_head = {"key": section.key, "title": section.title, "spec_doc_key": spec_doc_key}
        if budget.afford(_entries_cost((module_head,))):
            bounds = _take_bodies(
                budget,
                (
                    ("responsibility", section.responsibility),
                    ("out_of_scope", section.out_of_scope),
                ),
            )
            story_head: StoryModuleHead = {
                "key": section.key,
                "title": section.title,
                "spec_doc_key": spec_doc_key,
                "responsibility": bounds.get("responsibility"),
                "out_of_scope": bounds.get("out_of_scope"),
            }
            packet.core["module"] = story_head
    criteria, criteria_views = _criteria_with_scenarios(session, project_id, story, budget)
    packet.core["criteria"] = criteria
    views = _direct_relations(session, project_id, f"story:{story.story_id}")
    # Вопросы ищутся по всем задачам истории, а не по тем, что влезли в бюджет.
    tasks = story_context.story_tasks(session, project_id, story, views)
    questions = story_context.story_questions(
        session, project_id, story, [t["task_id"] for t in tasks]
    )
    task_entries = [_story_task_card(t) for t in tasks]
    own: dict[RelatedSlot, list[RelatedEntry]] = {
        "tasks": [*task_entries],
        "questions": [_story_question_card(q) for q in questions],
        "design": [
            _design_card(d)
            for d in story_context.story_design(story.story_id, views, criteria_views)
        ],
    }
    _relations_into(packet, session, project_id, views, budget, own=own)
    hints = story_context.open_question_hints(questions, _MAX_OPEN_QUESTIONS)
    packet.hints["open_questions"] = _affordable([_question_hint(h) for h in hints], budget)
    if wants_l2:
        trace = story_trace.story_trace(
            session,
            project_id,
            [t["task_id"] for t in tasks],
            known_adrs=frozenset(str(a.get("ref")) for a in packet.related["adrs"]),
        )
        vision = story_trace.story_vision(session, project_id, views)
        packet.l2 = {"vision": [*vision], **trace.slots}
        packet.l2_total = trace.total
        texts = story_context.open_task_texts(session, project_id, tasks)
        shown = task_entries[: len(packet.related["tasks"])]
        packet.task_texts = [(c, texts[c["task_id"]]) for c in shown if c["task_id"] in texts]
    return packet


def _put_task_texts(packet: _Packet, budget: _Budget) -> None:
    """Разложить тексты открытых задач по остатку бюджета, пока он есть.

    Первая не вошедшая целиком задача урезается, следующие остаются без текста. Место под
    пометку ``texts_truncated`` списано вместе с L2 (``_TEXTS_MARK_COST``).
    """
    full = False
    for card, texts in packet.task_texts:
        bodies: dict[str, str] = {}
        if not full:
            bodies = _take_bodies(
                budget, (("description", texts["description"]), ("acceptance", texts["acceptance"]))
            )
        card["description"] = bodies.get("description")
        card["acceptance"] = bodies.get("acceptance")
        cut = (card["description"], card["acceptance"]) != (
            texts["description"],
            texts["acceptance"],
        )
        card["texts_truncated"] = cut
        full = full or cut


def _story_task_card(raw: story_context.StoryTaskEntry) -> StoryTaskRelationCard:
    return {
        "ref": raw["ref"],
        "title": raw["title"],
        "why": raw["why"],
        "resolved": raw["resolved"],
        "task_id": raw["task_id"],
        "status": raw["status"],
        "type": raw["type"],
        "priority": raw["priority"],
        "blocked_by": [{"task_id": b["task_id"], "status": b["status"]} for b in raw["blocked_by"]],
    }


def _design_card(raw: story_context.DesignEntry) -> DesignCard:
    return {
        "ref": raw["ref"],
        "title": raw["title"],
        "why": raw["why"],
        "resolved": raw["resolved"],
        "note": raw["note"],
    }


def _story_question_card(raw: story_context.QuestionEntry) -> QuestionRelationCard:
    return {
        "ref": raw["ref"],
        "title": raw["title"],
        "why": raw["why"],
        "resolved": raw["resolved"],
        "question_id": raw["question_id"],
        "status": raw["status"],
        "priority": raw["priority"],
        "resolution": raw["resolution"],
        "resolved_by_adr": raw["resolved_by_adr"],
    }


def _question_hint(raw: Mapping[str, object]) -> OpenQuestionHint:
    relation = raw["relation"]
    return {
        "question_id": str(raw["question_id"]),
        "title": str(raw["title"]),
        "status": str(raw["status"]),
        "priority": str(raw["priority"]),
        "relation": None if relation is None else str(relation),
    }


# ---------------------------------------------------------------------------
# L2 enrichment — dependency chains + cross-doc links
# ---------------------------------------------------------------------------


def _l2_task_chains(session: Session, task: TaskModel) -> list[RelatedEntry]:
    """Return depends_on / dependents chains for ``related["dependencies"]``."""
    from cod_doc.services import plan_service

    try:
        forward = plan_service.forward_chain(session, task.task_id, project_id=task.project_id)
        reverse = plan_service.reverse_chain(session, task.task_id, project_id=task.project_id)
    except plan_service.TaskNotFoundInPlanError:
        return []

    deps: list[RelatedEntry] = []
    for entry in forward[:_MAX_CHAIN_DEPTH_TASKS]:
        deps.append(
            {
                "task_id": entry.task_id,
                "title": entry.title,
                "status": entry.status.value,
                "depth": entry.depth,
                "direction": "blocks",  # this task BLOCKS the target
            }
        )
    for entry in reverse[:_MAX_CHAIN_DEPTH_TASKS]:
        deps.append(
            {
                "task_id": entry.task_id,
                "title": entry.title,
                "status": entry.status.value,
                "depth": entry.depth,
                "direction": "blocked_by",  # target BLOCKS this task
            }
        )
    return deps


def _l2_document_links(session: Session, doc: DocumentModel) -> list[RelatedEntry]:
    """Return cross-document outgoing links for ``related["documents"]``."""
    stmt = (
        select(LinkModel, DocumentModel)
        .join(SectionModel, SectionModel.row_id == LinkModel.from_section_id)
        .join(DocumentModel, DocumentModel.doc_key == LinkModel.to_doc_key)
        .where(
            SectionModel.document_id == doc.row_id,
            LinkModel.to_doc_key.is_not(None),
            LinkModel.to_doc_key != doc.doc_key,
            DocumentModel.project_id == doc.project_id,
        )
        .limit(_MAX_CROSS_DOC_LINKS)
    )
    seen: set[str] = set()
    docs: list[RelatedEntry] = []
    for _link, target_doc in session.execute(stmt).all():
        if target_doc.doc_key in seen:
            continue
        seen.add(target_doc.doc_key)
        docs.append(
            {
                "doc_key": target_doc.doc_key,
                "title": target_doc.title,
                "type": target_doc.type,
                "why": "outgoing_link",
            }
        )
    return docs


# ---------------------------------------------------------------------------
# L3 enrichment — semantic search via ChromaDB (graceful fallback)
# ---------------------------------------------------------------------------


def _semantic_hits(
    session: Session, project_id: ProjectId, target_kind: str, target_id: str, query: str
) -> list[SearchHit]:
    """Run a semantic search over the project's ChromaDB index, if configured.

    Returns an empty list when the embedding backend is not available —
    keeps L3 callers safe in offline / placeholder-key setups.

    Запрос уходит эмбеддеру: под маской секретов, а у закрытого документа не уходит вовсе —
    его заголовок такая же часть документа (DEBT-103).
    """
    if not query.strip():
        return []

    try:
        from cod_doc.config import Config
        from cod_doc.core.embeddings import settings_from_config
        from cod_doc.core.reindex import search_documents

        cfg = Config.load()
        # ADO-071: ключ эмбеддера отдельный, поэтому и проверка отдельная —
        # офлайн-бэкендам ключ не нужен, сетевым обязателен.
        settings = settings_from_config(cfg)
        if not settings.is_usable:
            return []  # no embedding backend → graceful skip
        root = project_root.of(session, project_id)
        if root is None:
            return []  # записи индекса принадлежат корню: без него своих не отобрать
        policy = doc_privacy.policy_for(session, project_id, cfg)
        if target_kind == "document":
            doc = _resolve_document(session, project_id, target_id)
            if doc is None or doc_privacy.refusal(session, doc, policy):
                return []

        return search_documents(
            query=llm_privacy.mask(policy, query).text[:_SEMANTIC_QUERY_CHARS],
            chroma_path=cfg.chroma_path,
            settings=settings,
            project_root=str(root),
            n_results=_MAX_SEMANTIC_HITS,
        )
    except Exception:
        # Any backend hiccup — log? Not here; ContextService stays read-only & quiet.
        return []


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def _assemble(
    session: Session,
    project_id: ProjectId,
    target_kind: str,
    target_id: str,
    depth: str,
    budget: _Budget,
) -> _Packet:
    """Собрать L0/L1-пакет под ``target_kind`` и приложить отложенный L2-материал."""
    # L2 and L3 build on top of L1's body+relations work.
    base_depth = "L0" if depth == "L0" else "L1"
    wants_l2 = depth in {"L2", "L3"}

    if target_kind == "document":
        doc = _resolve_document(session, project_id, target_id)
        if doc is None:
            raise ValueError(f"Document not found: {target_id!r}")
        packet = _build_document_context(session, project_id, doc, base_depth, budget)
        if wants_l2:
            packet.l2 = {"documents": _l2_document_links(session, doc)}
        return packet

    if target_kind == "task":
        task = _resolve_task(session, project_id, target_id)
        if task is None:
            raise ValueError(f"Task not found: {target_id!r}")
        packet = _build_task_context(session, project_id, task, base_depth, budget)
        if wants_l2:
            packet.l2 = {"dependencies": _l2_task_chains(session, task)}
        return packet

    if target_kind == "plan":
        plan = _resolve_plan(session, project_id, target_id)
        if plan is None:
            raise ValueError(f"Plan not found: {target_id!r}")
        return _build_plan_context(session, project_id, plan, base_depth, budget)

    if target_kind == "module":
        module = _resolve_module(session, project_id, target_id)
        if module is None:
            raise ValueError(f"Module not found: {target_id!r}")
        return _build_module_context(session, project_id, module, base_depth, budget)

    if target_kind == "question":
        return _build_question_context(session, project_id, target_id, base_depth, budget)

    if target_kind == "adr":
        return _build_adr_context(session, project_id, target_id, base_depth, budget)

    if target_kind == "story":
        return _build_story_context(
            session, project_id, target_id, base_depth, budget, wants_l2=wants_l2
        )

    raise ValueError(
        f"Unknown target_kind {target_kind!r}. Expected one of: {', '.join(ContextTargetKind)}"
    )


# OQM-005: ``hints.open_questions`` — decisions-and-questions §4 («≤ 3 открытых
# question»). Связанные с целью идут первыми, добор — срочными по проекту.
_MAX_OPEN_QUESTIONS = 3
_QUESTION_TARGET_KINDS = {"document": "document", "task": "task"}


def _open_questions(
    session: Session, project_id: ProjectId, target_kind: str, target_id: str
) -> list[OpenQuestionHint]:
    link_kind = _QUESTION_TARGET_KINDS.get(target_kind)
    found = question_service.open_questions_for_context(
        session,
        project_id,
        target_kind=QuestionLinkKind(link_kind) if link_kind else None,
        target_ref=target_id if link_kind else None,
        limit=_MAX_OPEN_QUESTIONS,
    )
    return [_question_hint(entry) for entry in found]


def _master_stale(session: Session, project_id: ProjectId) -> bool:
    """MASTER проекта в ``stale_export``/``edited_in_place``/``conflict`` (RFC 27 F11).

    ``master_excerpt`` читается с диска, а не из БД: при дрейфе выдержка
    расходится с БД, и вызывающий должен об этом знать. Нет документа
    ``MASTER.md`` или путь небезопасен/файл нечитаем — судить не о чем, ``False``.
    """
    from cod_doc.services import projection_service

    root = project_root.of(session, project_id)
    if root is None:
        return False
    rows = session.execute(
        select(DocumentModel.row_id, DocumentModel.path).where(
            DocumentModel.project_id == project_id
        )
    ).all()
    master_id = next(
        (
            row_id
            for row_id, path in rows
            if projection_service.normalize_repo_path(path) == "MASTER.md"
        ),
        None,
    )
    if master_id is None:
        return False
    try:
        report = projection_service.detect_drift(session, master_id, root_path=root)
    except ValueError, OSError:
        return False
    return report.status in {
        projection_service.DriftStatus.STALE_EXPORT,
        projection_service.DriftStatus.EDITED_IN_PLACE,
        # ACU-001: правки с обеих сторон — выдержка с диска тем более не БД.
        projection_service.DriftStatus.CONFLICT,
    }


def read_master(path: Path) -> str | None:
    """Текст MASTER.md для ``master_content``; нет файла или не читается — ``None``."""
    try:
        return path.read_text(encoding="utf-8")
    except OSError, UnicodeDecodeError:
        return None


def context_get(
    session: Session,
    project_id: ProjectId,
    target_kind: str,
    target_id: str,
    depth: str = "L1",
    token_budget: int = 8000,
    master_content: str | None = None,
    clean: Callable[[str], str] | None = None,
) -> ContextPayload:
    """Assemble context for the given target at the requested depth.

    Parameters
    ----------
    session:        Active SQLAlchemy session (read-only queries).
    project_id:     DB row_id of the owning project.
    target_kind:    One of ``document``, ``task``, ``plan``, ``module``, ``question``,
                    ``adr``, ``story``.
    target_id:      doc_key / task_id / plan scope / module_id / question_id / adr_id /
                    story_id. Для question/adr L2/L3 деградирует до L1.
    depth:          ``L0`` (metadata) | ``L1`` (body + direct relations) |
                    ``L2`` (L1 + dependency chains + cross-document links; у story —
                    ADR, коммиты и документы её задач, выдержки видения, тексты
                    открытых задач) |
                    ``L3`` (L2 + semantic search hits when embeddings are configured).
    token_budget:   Token ceiling, который соблюдается (CUR-014):
                    ``meta.tokens_used <= token_budget`` для всего пакета,
                    кроме ``target_summary`` — тот включается всегда. Текст
                    режется, а L2/L3-материал, не влезший целиком, не
                    добавляется; тогда ``meta.effective_depth`` ниже
                    ``depth``, а ``meta.truncated`` — ``True``.
    master_content: Optional pre-loaded MASTER.md text for master_excerpt.
                    Выдержка читается с диска, не из БД, поэтому рядом с ней
                    в ``core`` едет ``master_stale: bool`` (RFC 27 F11):
                    ``True`` — документ ``MASTER.md`` в ``stale_export``,
                    ``edited_in_place`` или ``conflict``, содержимое выдержки
                    расходится с БД
                    и доверять ему нельзя. Флаг учитывается в бюджете; не
                    влезла выдержка — нет и флага.
    clean:          Что сделать с текстом до обрезки; пакет для модели передаёт
                    маску секретов: разрезанный секрет выражение не узнает.
    """
    if depth not in _VALID_DEPTHS:
        raise ValueError(f"Invalid depth {depth!r}. Expected one of {sorted(_VALID_DEPTHS)}")

    budget = _Budget(token_budget * _CHARS_PER_TOKEN, clean)

    # Master excerpt. Место под ``master_stale`` резервируется до выдержки:
    # флаг едет только вместе с ней, и выдержка без флага недопустима.
    master_excerpt: str | None = None
    master_stale = False
    if master_content:
        master_stale = _master_stale(session, project_id)
        stale_cost = _entries_cost(({"master_stale": master_stale},))
        master_excerpt = budget.take(
            master_content, _MASTER_EXCERPT_CHARS, share=budget.remaining - stale_cost
        )
        if master_excerpt:
            budget.charge(stale_cost)

    packet = _assemble(session, project_id, target_kind, target_id, depth, budget)
    # История кладёт свои вопросы сама: добор срочными по проекту к ней не относится.
    if depth != "L0" and target_kind != "story":
        packet.hints["open_questions"] = _affordable(
            [
                e
                for e in _open_questions(session, project_id, target_kind, target_id)
                if not (target_kind == "question" and e["question_id"] == target_id)
            ],
            budget,
        )

    # L2: цепочки, кросс-ссылки и след реализации истории идут в пакет только целиком. Не влезли —
    # пакет честно деградирует до L1, вместо тихого перебора бюджета.
    effective_depth = "L1" if target_kind in _NO_L2_KINDS and depth in {"L2", "L3"} else depth
    l2_held = False
    if packet.l2 is not None:
        marks = _TEXTS_MARK_COST * len(packet.task_texts)
        if budget.afford(marks + sum(_entries_cost(entries) for entries in packet.l2.values())):
            for slot, entries in packet.l2.items():
                packet.related[slot] = [*packet.related.get(slot, []), *entries]
            packet.related_total |= packet.l2_total
            l2_held = True
        else:
            effective_depth = "L1"

    # L3: semantic search on top of L2 — и только если L2 состоялся.
    if depth == "L3":
        packet.related["semantic"] = []
        if effective_depth == depth:
            hits = _semantic_hits(
                session, project_id, target_kind, target_id, packet.semantic_query
            )
            if budget.afford(_entries_cost(hits)):
                packet.related["semantic"] = hits
            else:
                effective_depth = "L2"

    if l2_held:
        _put_task_texts(packet, budget)

    if master_excerpt:
        packet.core["master_excerpt"] = master_excerpt
        packet.core["master_stale"] = master_stale

    return {
        "target_summary": packet.target_summary,
        "core": packet.core,
        "related": packet.related,
        "hints": packet.hints,
        "meta": {
            "depth": depth,
            "effective_depth": effective_depth,
            "tokens_used": max(1, budget.used // _CHARS_PER_TOKEN),
            "truncated": budget.truncated,
            "related_total": packet.related_total,
            "generated_at": datetime.now(UTC).isoformat(),
        },
    }
