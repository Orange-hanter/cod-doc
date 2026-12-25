"""Shared DB session helpers for MCP tool modules."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from cod_doc.services.serializers import task_to_dict as task_to_dict  # re-export (ADO-041)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.config import ProjectEntry
    from cod_doc.domain.entities import Document, UserStory
    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.story_service import StoryRoles


def _resolve(project: str | None) -> str:
    """Cycle-4: resolve ``project`` (or fall back to workspace default).

    Raises ValueError with a hint when neither argument nor default is set —
    so a fresh agent sees actionable guidance, not a None-key lookup.
    """
    from cod_doc.mcp.tools._workspace import resolve as _ws_resolve

    return _ws_resolve(project)


def session_factory(project: str | None) -> tuple[sessionmaker[Session], ProjectEntry]:
    """Return (sessionmaker, ProjectEntry) for the given project slug.

    Cycle-4: ``project=None`` triggers fallback to
    :func:`cod_doc.mcp.tools._workspace.get` (set via ``set_default_project``).
    Falsy value with no default raises ValueError with a hint.
    """
    from cod_doc.config import Config
    from cod_doc.infra.db import db_for_entry

    name = _resolve(project)
    cfg = Config.load()
    entry = cfg.get_project(name)
    if not entry:
        raise ValueError(f"Project not found: {name!r} — run 'cod-doc project add' first.")
    factory, _engine = db_for_entry(entry)
    _enter_project(factory, name)
    return factory, entry


def _enter_project(factory: sessionmaker[Session], slug: str) -> None:
    """CLO-036: удалённый вызывающий входит только в проект, где он участник.

    Роль ``reader`` пускается только в тулы чтения (``mcp/access_policy``):
    проверка записи в ``emit`` откатывает БД, но не файлы, сеть и LLM до неё.
    Без привязанного владельца токена (stdio, локальный демон без хранилища
    доступа) — ни запроса в БД, ни проверки.
    """
    from cod_doc.services import request_identity

    if request_identity.current() is None:
        return
    from sqlalchemy import select

    from cod_doc.infra.models import ProjectModel

    with factory() as session:
        uid = session.scalar(select(ProjectModel.uid).where(ProjectModel.slug == slug))
    role = request_identity.enter_project(uid, slug)
    if role not in (request_identity.ROLE_READER, request_identity.ROLE_RESPONDER):
        return
    from cod_doc.mcp.access_policy import ASSIST_TURN_TOOLS, QUESTION_ANSWER_TOOLS, READER_TOOLS

    tools = request_identity.current_tools()
    # Поверх чтения слабые роли пускаются в «ответ на вопрос»: право на
    # конкретный вопрос решает объектная проверка в question_service
    # (check_question_answer), здесь — только имя тула. Гейт обязан стоять и
    # для responder'а: проверка в emit откатит запись, но не побочные эффекты
    # до неё (doc_export пишет файлы, sync_* ходит в сеть, *_analyze зовёт LLM).
    # Ход ассистента зовёт LLM — именно такой эффект, поэтому ASSIST_TURN_TOOLS входит
    # только вместе с объектной проверкой и квотой участника в assist_service.turn_start.
    allowed = READER_TOOLS | QUESTION_ANSWER_TOOLS | ASSIST_TURN_TOOLS
    if tools is None or not tools <= allowed:
        names = ", ".join(sorted(tools or ())) or "?"
        msg = f"роль {role!r} в {slug!r}: тул {names} не из списка чтения/ответов/хода ассистента"
        raise request_identity.AccessDeniedError(msg)


def require_project_id(session: Session, project: str | None) -> ProjectId:
    """Look up DB project row_id by slug; raise ValueError if missing.

    Cycle-4: ``project=None`` falls back to workspace default.
    """
    from cod_doc.services.project_lookup import require_project_id as _require

    return _require(session, _resolve(project))


class SectionHead(TypedDict):
    anchor: str
    heading: str
    level: int
    position: int
    content_hash: str
    head_revision_id: str | None


class DocPayload(TypedDict):
    """Метаданные документа в ответах MCP."""

    doc_key: str
    title: str
    type: str
    status: str
    sensitivity: str
    source_of_truth: bool
    owner: str | None
    path: str
    projection_hash: str | None
    last_updated: str | None
    #: Дописывают отдельные тулы поверх метаданных.
    sections: NotRequired[list[SectionHead]]
    dry_run: NotRequired[bool]
    idempotent_replay: NotRequired[bool]
    recommended_skills: NotRequired[list[str]]


def doc_to_dict(d: Document) -> DocPayload:
    return {
        "doc_key": d.doc_key,
        "title": d.title,
        "type": d.type.value,
        "status": d.status.value,
        "sensitivity": d.sensitivity.value,
        "source_of_truth": d.source_of_truth,
        "owner": d.owner,
        "path": d.path,
        "projection_hash": d.projection_hash,
        "last_updated": d.last_updated.isoformat() if d.last_updated else None,
    }


def story_to_dict(
    s: UserStory, roles: StoryRoles, section_key: str | None = None
) -> dict[str, Any]:
    """ADO-143: ``section`` отдаём ключом секции, а не её row_id — наружу
    полезен слаг, по которому можно позвать ``story_set_section``.

    PER-013: ``roles`` — из ``story_service.role_labels``; ``persona`` оставлен
    для совместимости и выводится из рёбер."""
    return {
        "story_id": s.story_id,
        "persona": roles["persona"],
        "acted_by": roles["acted_by"],
        "concerns": roles["concerns"],
        "narrative": s.narrative,
        "status": s.status.value,
        "priority": s.priority.value,
        "section": section_key,
    }
