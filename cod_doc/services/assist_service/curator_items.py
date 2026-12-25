"""Пункт очереди куратора как предмет линзы ``curator_item`` (RFC 37 §14.2, §22; ASI-072).

У пункта ``curator_service.next`` нет идентификатора: ключ — ``<kind>:<ref>`` поверх формы
пункта (контракт RFC 25 не меняется). ``question_link`` несёт в ``ref`` пробелы и «→» —
они заменяются на ``>``; прочие пробелы — ``%20``. ``finding`` открывает свою линзу,
агрегаты (``unplaced``, ``proposals``, ``sync_conflict``) устойчивого предмета не имеют.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from cod_doc.infra.models import ProjectModel
from cod_doc.services import curator_service, project_root

from .errors import AssistTargetError

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId
    from cod_doc.services.curator_payloads import PriorityItem

__all__ = [
    "SUPPORTED_KINDS",
    "curator_item_key",
    "find_item",
    "mentioned_refs",
    "paths_for",
    "queue",
    "subject_of",
]

SUPPORTED_KINDS: Final = frozenset(
    {"drift", "link", "master", "question_link", "question_answered", "question"}
)
#: Пункт ищется во всей очереди, а не в первых ``limit`` (по умолчанию 10).
QUEUE_LIMIT: Final = 10_000
_ARROW: Final = " → "
_SPACE: Final = "%20"


def curator_item_key(item: Mapping[str, object]) -> str | None:
    """``'<kind>:<ref>'`` без пробелов; ``None`` у ``finding`` и агрегатов."""
    kind, ref = str(item["kind"]), str(item["ref"])
    if kind not in SUPPORTED_KINDS:
        return None
    return f"{kind}:{ref.replace(_ARROW, '>').replace(' ', _SPACE)}"


def queue(
    session: Session, project_id: ProjectId, *, skip_links: bool, limit: int = QUEUE_LIMIT
) -> list[PriorityItem]:
    """Очередь ``curator_service.next`` (по умолчанию вся); корень — ``project_root``."""
    slug, root = paths_for(session, project_id)
    card = curator_service.next(
        session, project_id=project_id, root_path=root, master_path=root / "MASTER.md",
        limit=limit, project_slug=slug, skip_links=skip_links,
    )  # fmt: skip
    return list(card["priority"])


def paths_for(session: Session, project_id: ProjectId) -> tuple[str, Path]:
    """``(слаг, корень рабочей копии)``; ``MASTER.md`` лежит в корне."""
    project = session.get(ProjectModel, project_id)
    assert project is not None
    return project.slug, project_root.resolve(project)


def find_item(session: Session, project_id: ProjectId, key: str) -> PriorityItem:
    """Пункт текущей очереди по ключу; нет — ``AssistTargetError``.

    Обход секций корпуса (``skip_links=False``) нужен только пункту ``link``.
    """
    kind = key.partition(":")[0]
    if kind not in SUPPORTED_KINDS:
        hint = "у finding своя линза" if kind == "finding" else "у пункта нет устойчивого предмета"
        raise AssistTargetError("curator_item", key, hint)
    for item in queue(session, project_id, skip_links=kind != "link"):
        if curator_item_key(item) == key:
            return item
    raise AssistTargetError("curator_item", key, "пункт очереди закрыт")


def mentioned_refs(key: str) -> tuple[str, ...]:
    """Все источники пункта: предмет и, у ``question_link``, цель ссылки (после ``>``)."""
    subject = subject_of(key)
    kind, _, ref = key.partition(":")
    link = ref.replace(_SPACE, " ").partition(">")[2] if kind == "question_link" else ""
    return tuple(r for r in (subject, link) if r)


def subject_of(key: str) -> str | None:
    """Предмет пункта в грамматике RFC 39: документ, секция, вопрос или файл (``master``)."""
    kind, _, ref = key.partition(":")
    ref = ref.replace(_SPACE, " ")
    if kind == "drift":
        return f"document:{ref}"
    if kind == "link":
        return f"section:{ref}" if "#" in ref else f"document:{ref}"
    if kind == "master":
        return f"code:{ref}"
    if kind in SUPPORTED_KINDS:  # question, question_answered, question_link
        return f"question:{ref.partition('>')[0]}"
    return None
