"""
Обработчики инструментов агента.
"""

from __future__ import annotations

import json
import subprocess
from typing import TYPE_CHECKING, TypedDict, final

from cod_doc.agent.tool_defs import TOOL_DEFINITIONS
from cod_doc.core.context import get_context
from cod_doc.core.embeddings import EmbeddingSettings
from cod_doc.core.hash_calc import calc_hash, make_ref
from cod_doc.core.project import Project, Task, TaskStatus
from cod_doc.core.reindex import reindex_project
from cod_doc.core.reindex import search_documents as _search_docs

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.core.reindex import ReindexResult, SearchHit
    from cod_doc.domain.entities import Link
    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonObject
    from cod_doc.services.plan_service import ChainEntry
    from cod_doc.services.serializers import PersonaRefPayload

# Re-export for backward compatibility
__all__ = ["TOOL_DEFINITIONS", "ToolExecutor"]


# ── Ответы тулов ──────────────────────────────────────────────────────────────


@final
class ErrorPayload(TypedDict):
    error: str


@final
class FilePagePayload(TypedDict):
    content: str
    page: int
    total_pages: int
    path: str


class WrittenPayload(TypedDict):
    written: str
    hash: str
    bytes: int


class FileListPayload(TypedDict):
    files: list[str]
    count: int


class FileHashPayload(TypedDict):
    path: str
    hash: str


class HashesUpdatedPayload(TypedDict):
    updated: int
    warnings: list[str]
    target: str


class RefPayload(TypedDict):
    ref: str


class TaskCreatedPayload(TypedDict):
    created: str
    title: str


class TaskDonePayload(TypedDict):
    done: str
    title: str


class TaskFailedPayload(TypedDict):
    failed: str
    reason: str


class CommitPayload(TypedDict):
    committed: bool
    message: str
    branch: str | None


class AnswerPayload(TypedDict):
    answer: str


class BlockedPayload(TypedDict):
    blocked: bool
    question: str
    context: str


class ProjectStatusPayload(TypedDict):
    project: str
    stats: Mapping[str, object]
    next_actions: Mapping[str, object]


class SearchPayload(TypedDict):
    results: list[SearchHit]
    count: int


class ChainLinkPayload(TypedDict):
    task_id: str
    title: str
    status: str
    depth: int


class ChainPayload(TypedDict):
    chain: list[ChainLinkPayload]


class ReadyTasksPayload(TypedDict):
    tasks: list[Mapping[str, object]]


class DocBodyPayload(TypedDict):
    doc_key: str
    body: str
    total_lines: int


class LinkPayload(TypedDict):
    raw: str
    kind: str
    resolved: bool
    to_doc_key: str | None
    to_task_id: str | None
    broken_reason: str | None


class LinkListPayload(TypedDict):
    doc_key: str
    links: list[LinkPayload]


class CriterionPayload(TypedDict):
    position: int
    criterion: str
    met: bool


@final
class StoryPayload(TypedDict):
    story_id: str
    persona: str
    acted_by: list[PersonaRefPayload]
    concerns: list[PersonaRefPayload]
    narrative: str
    status: str
    priority: str
    acceptance_criteria: list[CriterionPayload]


def _chain_payload(chain: list[ChainEntry]) -> ChainPayload:
    return {
        "chain": [
            {"task_id": e.task_id, "title": e.title, "status": e.status.value, "depth": e.depth}
            for e in chain
        ]
    }


# ── Обработчики инструментов ──────────────────────────────────────────────────


class ToolExecutor:
    """Выполняет вызовы инструментов от имени агента."""

    # Обрезка тела документа в doc_body-туле: защита контекста агента от
    # мегадокументов. 300 строк ≈ разумный превью-бюджет.
    _DOC_PREVIEW_LINES = 300

    def __init__(
        self,
        project: Project,
        on_ask_human: Callable[[str, str], str] | None = None,
        chroma_path: str | None = None,
        embedding: EmbeddingSettings | None = None,
    ) -> None:
        self.project = project
        self.root = project.entry.root
        self.on_ask_human = on_ask_human
        self.chroma_path = chroma_path
        # ADO-071: настройки эмбеддера приезжают одним объектом и больше не
        # выводятся из ключа/endpoint чат-провайдера.
        self.embedding = embedding or EmbeddingSettings()
        self._blocked = False
        self._blocked_question: str | None = None

    @property
    def is_blocked(self) -> bool:
        return self._blocked

    def execute(self, name: str, arguments: str | JsonObject) -> str:
        """Вызвать инструмент по имени. Возвращает строку-результат."""
        args: JsonObject = json.loads(arguments) if isinstance(arguments, str) else arguments
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return json.dumps({"error": f"Неизвестный инструмент: {name}"})
        try:
            result = handler(**args)
            return (
                json.dumps(result, ensure_ascii=False, indent=2)
                if not isinstance(result, str)
                else result
            )
        except Exception as e:
            return json.dumps({"error": str(e)})

    # ── File tools ────────────────────────────────────────────────────────────

    def _resolve(self, path: str) -> Path:
        p = self.root / path.lstrip("/")
        # Защита от path traversal
        p = p.resolve()
        if not str(p).startswith(str(self.root.resolve())):
            raise ValueError(f"Путь за пределами проекта: {path}")
        return p

    def _tool_read_file(self, path: str, page: int = 1) -> FilePagePayload | ErrorPayload:
        p = self._resolve(path)
        if not p.exists():
            return {"error": f"Файл не найден: {path}"}
        lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
        page_size = 200
        total = max(1, (len(lines) + page_size - 1) // page_size)
        start = (page - 1) * page_size
        return {
            "content": "".join(lines[start : start + page_size]),
            "page": page,
            "total_pages": total,
            "path": path,
        }

    def _tool_write_file(self, path: str, content: str) -> WrittenPayload:
        p = self._resolve(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        h = calc_hash(p)
        return {"written": path, "hash": h, "bytes": len(content.encode())}

    def _tool_list_files(
        self, directory: str = ".", pattern: str = "*"
    ) -> FileListPayload | ErrorPayload:
        d = self._resolve(directory)
        if not d.exists():
            return {"error": f"Директория не найдена: {directory}"}
        files = [str(f.relative_to(self.root)) for f in d.glob(pattern) if f.is_file()]
        return {"files": sorted(files), "count": len(files)}

    def _tool_calc_hash(self, path: str) -> FileHashPayload | ErrorPayload:
        p = self._resolve(path)
        if not p.exists():
            return {"error": f"Файл не найден: {path}"}
        return {"path": path, "hash": f"sha:{calc_hash(p)}"}

    def _tool_get_context(self, ref: str, depth: str = "L1") -> Mapping[str, object]:
        return get_context(ref, self.root, depth=depth)

    def _tool_update_master_hashes(self) -> HashesUpdatedPayload | ErrorPayload:
        # DEBT-009: через hash_service — реестр, заведённый документом, живёт в
        # БД; прямой update_hashes переписал бы файл, а БД (её читают куратор,
        # routine и repair) осталась бы с протухшими хэшами.
        from cod_doc.infra.db import transactional
        from cod_doc.services import hash_service
        from cod_doc.services.project_lookup import require_project_id

        entry = self.project.entry
        sf = self._make_db_session()
        with transactional(sf) as session:
            project_id = require_project_id(session, entry.name)
            in_db = hash_service.registry_in_db(session, project_id, entry.master_path, entry.root)
            if not in_db and not entry.master_path.exists():
                return {"error": "MASTER.md не найден"}
            n, warns = hash_service.update_master_hashes(
                session,
                project_id,
                entry.master_path,
                author="agent:orchestrator",
                root_path=entry.root,
            )
        return {"updated": n, "warnings": warns, "target": "db" if in_db else "file"}

    def _tool_make_ref(self, path: str) -> RefPayload | ErrorPayload:
        p = self._resolve(path)
        if not p.exists():
            return {"error": f"Файл не найден: {path}"}
        return {"ref": make_ref(p, self.root)}

    # ── Task tools ────────────────────────────────────────────────────────────

    def _tool_create_task(
        self,
        title: str,
        description: str = "",
        priority: int = 5,
        context_refs: list[str] | None = None,
    ) -> TaskCreatedPayload:
        task = Task(
            title=title, description=description, priority=priority, context_refs=context_refs or []
        )
        self.project.add_task(task)
        return {"created": task.id, "title": task.title}

    def _tool_complete_task(self, task_id: str, result: str = "") -> TaskDonePayload | ErrorPayload:
        t = self.project.update_task(task_id, status=TaskStatus.DONE, result=result)
        if not t:
            return {"error": f"Задача не найдена: {task_id}"}
        return {"done": task_id, "title": t.title}

    def _tool_fail_task(self, task_id: str, reason: str) -> TaskFailedPayload | ErrorPayload:
        t = self.project.update_task(task_id, status=TaskStatus.FAILED, result=reason)
        if not t:
            return {"error": f"Задача не найдена: {task_id}"}
        return {"failed": task_id, "reason": reason}

    # ── Git tools ─────────────────────────────────────────────────────────────

    def _tool_git_commit(
        self, message: str, files: list[str] | None = None, branch: str | None = None
    ) -> CommitPayload | ErrorPayload:
        root = str(self.root)
        try:
            if branch:
                subprocess.run(
                    ["git", "checkout", "-b", branch], cwd=root, check=True, capture_output=True
                )
            if files:
                subprocess.run(["git", "add", *files], cwd=root, check=True, capture_output=True)
            else:
                subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
            result = subprocess.run(
                ["git", "commit", "-m", message], cwd=root, capture_output=True, text=True
            )
            if result.returncode != 0:
                return {"error": result.stderr.strip()}
            return {"committed": True, "message": message, "branch": branch}
        except subprocess.CalledProcessError as e:
            return {"error": e.stderr.decode() if e.stderr else str(e)}

    # ── Meta tools ────────────────────────────────────────────────────────────

    def _tool_ask_human(self, question: str, context: str = "") -> AnswerPayload | BlockedPayload:
        self._blocked = True
        self._blocked_question = question
        if self.on_ask_human:
            answer = self.on_ask_human(question, context)
            self._blocked = False
            return {"answer": answer}
        return {"blocked": True, "question": question, "context": context}

    def _tool_get_project_status(self) -> ProjectStatusPayload:
        return {
            "project": self.project.entry.name,
            "stats": self.project.stats(),
            "next_actions": self.project.extract_next_actions(),
        }

    # ── ChromaDB tools ────────────────────────────────────────────────────────

    def _tool_search_documents(
        self, query: str, n_results: int = 5
    ) -> SearchPayload | ErrorPayload:
        if not self.chroma_path:
            return {"error": "ChromaDB не настроен. Укажите chroma_path в конфиге."}
        try:
            from cod_doc.config import Config
            from cod_doc.services import llm_privacy

            masks = llm_privacy.load_policy(None, extra_mask=Config.load().privacy.mask)
            hits = _search_docs(
                query=llm_privacy.mask(masks, query).text,  # запрос уходит эмбеддеру
                chroma_path=self.chroma_path,
                settings=self.embedding,
                project_root=str(self.root),
                n_results=n_results,
            )
            return {"results": hits, "count": len(hits)}
        except ImportError as e:
            return {"error": str(e)}
        except Exception as e:
            return {"error": f"ChromaDB ошибка: {e}"}

    def _tool_reindex_project(self) -> ReindexResult | ErrorPayload:
        if not self.chroma_path:
            return {"error": "ChromaDB не настроен. Укажите chroma_path в конфиге."}
        try:
            from cod_doc.config import Config
            from cod_doc.infra.db import transactional
            from cod_doc.services import doc_privacy, llm_privacy

            # Без проекта в БД метки документов не узнать: ошибка, а не индексация без правил.
            with transactional(self._make_db_session(), commit=False) as session:
                project_id = self._project_db_id(session)
                policy = doc_privacy.policy_for(session, project_id, Config.load())
                return reindex_project(
                    self.root,
                    self.chroma_path,
                    settings=self.embedding,
                    refuse=doc_privacy.file_gate(session, project_id, self.root, policy),
                    clean=llm_privacy.masker(policy),
                )
        except ImportError as e:
            return {"error": str(e)}
        except Exception as e:
            return {"error": f"Reindex ошибка: {e}"}

    # ── Plan graph tools (B1) ─────────────────────────────────────────────────

    def _make_db_session(self) -> sessionmaker[Session]:
        from cod_doc.mcp.tools._db import session_factory

        sf, _ = session_factory(self.project.entry.name)
        return sf

    def _project_db_id(self, session: Session) -> ProjectId:
        """row_id проекта оркестратора — скоуп для чтений по task_id / plan_scope (AFT-023).

        Через ``project_service``, а не ``require_project_id`` из
        ``cod_doc.mcp.tools._db``. Остальные хелперы оркестратора (сессия,
        сериализация задач) по-прежнему берутся оттуда — здесь новой
        зависимости на MCP-слой не добавляется.
        """
        from cod_doc.services import project_service

        return project_service.row_id_for_slug(session, self.project.entry.name)

    def _tool_plan_forward_chain(self, task_id: str) -> ChainPayload | ErrorPayload:
        try:
            from cod_doc.infra.db import transactional
            from cod_doc.services import plan_service
            from cod_doc.services.plan_service import TaskNotFoundInPlanError
            from cod_doc.services.project_lookup import require_project_id

            sf = self._make_db_session()
            try:
                with transactional(sf) as session:
                    chain = plan_service.forward_chain(
                        session,
                        task_id,
                        project_id=require_project_id(session, self.project.entry.name),
                    )
            except TaskNotFoundInPlanError:
                return {"error": f"Task '{task_id}' not found in any DB plan"}
            return _chain_payload(chain)
        except Exception as e:
            return {"error": str(e)}

    def _tool_plan_reverse_chain(self, task_id: str) -> ChainPayload | ErrorPayload:
        try:
            from cod_doc.infra.db import transactional
            from cod_doc.services import plan_service
            from cod_doc.services.plan_service import TaskNotFoundInPlanError
            from cod_doc.services.project_lookup import require_project_id

            sf = self._make_db_session()
            try:
                with transactional(sf) as session:
                    chain = plan_service.reverse_chain(
                        session,
                        task_id,
                        project_id=require_project_id(session, self.project.entry.name),
                    )
            except TaskNotFoundInPlanError:
                return {"error": f"Task '{task_id}' not found in any DB plan"}
            return _chain_payload(chain)
        except Exception as e:
            return {"error": str(e)}

    def _tool_plan_ready(self, plan_scope: str, limit: int = 5) -> ReadyTasksPayload | ErrorPayload:
        try:
            from cod_doc.infra.db import transactional
            from cod_doc.services import plan_service
            from cod_doc.services.project_lookup import require_project_id
            from cod_doc.services.serializers import task_to_dict

            sf = self._make_db_session()
            with transactional(sf) as session:
                project_id = require_project_id(session, self.project.entry.name)
                plan = plan_service.get_by_scope(session, plan_scope, project_id=project_id)
                if plan is None or plan.row_id is None:
                    return {"error": f"Plan '{plan_scope}' not found"}
                tasks = plan_service.ready(session, plan.row_id, limit=limit, project_id=project_id)
            return {"tasks": [task_to_dict(t) for t in tasks]}
        except Exception as e:
            return {"error": str(e)}

    # ── Story / doc tools (B2) ────────────────────────────────────────────────

    def _tool_doc_body(self, doc_key: str) -> DocBodyPayload | ErrorPayload:
        try:
            from cod_doc.infra.db import transactional
            from cod_doc.services import doc_service
            from cod_doc.services.project_lookup import require_project_id

            sf = self._make_db_session()
            with transactional(sf) as session:
                project_id = require_project_id(session, self.project.entry.name)
                doc = doc_service.get(session, project_id, doc_key)
                if doc is None or doc.row_id is None:
                    return {"error": f"Document '{doc_key}' not found"}
                body = doc_service.render_body(session, doc.row_id, project_id=project_id)

            if body is None:
                return {"error": f"Document '{doc_key}' has no body"}
            lines = body.splitlines()
            preview = "\n".join(lines[: self._DOC_PREVIEW_LINES])
            hidden = len(lines) - self._DOC_PREVIEW_LINES
            tail = f"\n[... +{hidden} строк пропущено]" if hidden > 0 else ""
            return {"doc_key": doc_key, "body": preview + tail, "total_lines": len(lines)}
        except Exception as e:
            return {"error": str(e)}

    def _tool_link_list(self, doc_key: str) -> LinkListPayload | ErrorPayload:
        try:
            from cod_doc.infra.db import transactional
            from cod_doc.services import doc_service, link_service
            from cod_doc.services.project_lookup import require_project_id

            sf = self._make_db_session()
            with transactional(sf) as session:
                project_id = require_project_id(session, self.project.entry.name)
                doc = doc_service.get(session, project_id, doc_key)
                if doc is None or doc.row_id is None:
                    return {"error": f"Document '{doc_key}' not found"}
                links: list[Link] = []
                for sec in doc_service.get_sections(session, doc.row_id, project_id=project_id):
                    if sec.row_id is not None:
                        links.extend(link_service.list_for_section(session, sec.row_id))

            return {
                "doc_key": doc_key,
                "links": [
                    {
                        "raw": lk.raw,
                        "kind": lk.kind.value,
                        "resolved": lk.resolved,
                        "to_doc_key": lk.to_doc_key,
                        "to_task_id": lk.to_task_id,
                        "broken_reason": lk.broken_reason,
                    }
                    for lk in links
                ],
            }
        except Exception as e:
            return {"error": str(e)}

    def _tool_story_get(self, story_id: str) -> StoryPayload | ErrorPayload:
        try:
            from cod_doc.infra.db import transactional
            from cod_doc.services import story_service
            from cod_doc.services.project_lookup import require_project_id

            sf = self._make_db_session()
            with transactional(sf) as session:
                project_id = require_project_id(session, self.project.entry.name)
                story = story_service.get(session, story_id, project_id=project_id)
                if story is None:
                    return {"error": f"Story '{story_id}' not found"}
                criteria = story_service.list_acceptance(session, story_id, project_id=project_id)
                roles = story_service.role_labels(session, project_id=project_id, stories=[story])
            return {
                "story_id": story.story_id,
                **roles[story.story_id],
                "narrative": story.narrative,
                "status": story.status.value,
                "priority": story.priority.value,
                "acceptance_criteria": [
                    {"position": c.position, "criterion": c.criterion, "met": c.met}
                    for c in criteria
                ],
            }
        except Exception as e:
            return {"error": str(e)}
