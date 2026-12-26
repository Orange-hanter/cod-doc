"""PER-004 (RFC 42 §3.3): теги истории — рынок и юрформа (``market:ru``, ``legal:entity``).

Живут в ``story_tag`` (миграция 0005) над общим справочником ``tag`` проекта.
Набор задаётся целиком; связи снимаются по строке, не bulk-запросом, чтобы
удаление попало в журнал синхронизации. Строки ``tag`` без связей не чистятся.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.domain.entities import EntityKind
from cod_doc.infra.models import StoryTagModel, TagModel, UserStoryModel
from cod_doc.services import activity_service
from cod_doc.services.validation import ValidationError

from ._internals import _diff, _require_story

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

_TAG_RE = re.compile(r"[a-z0-9][a-z0-9:_.-]{0,63}")


def _normalise(tags: Sequence[str]) -> list[str]:
    """strip + lower, без повторов; все неверные теги — одной ошибкой."""
    out: list[str] = []
    bad: list[str] = []
    for raw in tags:
        tag = raw.strip().lower()
        if not _TAG_RE.fullmatch(tag):
            bad.append(repr(raw))
        elif tag not in out:
            out.append(tag)
    if bad:
        raise ValidationError(
            "story_tag_invalid",
            f"неверный тег: {', '.join(bad)} — 1–64 символа [a-z0-9:_.-], первый — буква или цифра",
        )
    return out


def get_tags(session: Session, *, project_id: ProjectId, story_id: str) -> list[str]:
    model = _require_story(session, story_id, project_id=project_id)
    return sorted(
        session.scalars(
            select(TagModel.name)
            .join(StoryTagModel, StoryTagModel.tag_id == TagModel.row_id)
            .where(StoryTagModel.story_id == model.row_id)
        )
    )


def tags_by_story(session: Session, *, project_id: ProjectId) -> dict[str, list[str]]:
    """``get_tags`` для всех историй проекта одним запросом; истории без тегов не попадают."""
    out: dict[str, list[str]] = {}
    for story_id, name in session.execute(
        select(UserStoryModel.story_id, TagModel.name)
        .join(StoryTagModel, StoryTagModel.story_id == UserStoryModel.row_id)
        .join(TagModel, TagModel.row_id == StoryTagModel.tag_id)
        .where(UserStoryModel.project_id == project_id)
        .order_by(TagModel.name)
    ):
        out.setdefault(story_id, []).append(name)
    return out


def set_tags(
    session: Session,
    *,
    project_id: ProjectId,
    story_id: str,
    tags: Sequence[str],
    author: str,
) -> list[str]:
    """Заменить теги истории; повтор того же набора ничего не пишет. Возвращает набор по имени."""
    model = _require_story(session, story_id, project_id=project_id)
    want = _normalise(tags)
    have = {
        name: link
        for link, name in session.execute(
            select(StoryTagModel, TagModel.name)
            .join(TagModel, TagModel.row_id == StoryTagModel.tag_id)
            .where(StoryTagModel.story_id == model.row_id)
        )
    }
    new = sorted(want)
    if set(have) == set(want):
        return new

    for name, link in have.items():
        if name not in want:
            session.delete(link)
    known = {
        t.name: t
        for t in session.scalars(
            select(TagModel).where(TagModel.project_id == project_id, TagModel.name.in_(want))
        )
    }
    for name in want:
        if name in have:
            continue
        tag = known.get(name)
        if tag is None:
            tag = TagModel(project_id=project_id, name=name)
            session.add(tag)
            session.flush()
        session.add(StoryTagModel(story_id=model.row_id, tag_id=tag.row_id))
    model.last_updated = datetime.now(UTC)
    session.flush()

    old = sorted(have)
    activity_service.write_revision_and_emit_event(
        session,
        project_id=project_id,
        entity_kind=EntityKind.STORY,
        entity_id=model.row_id,
        author=author,
        diff=_diff("tags", old=old, new=new),
        reason=None,
        activity_kind="story.tags_changed",
        activity_scope_kind="story",
        activity_scope_id=model.story_id,
        activity_payload={"old_tags": old, "new_tags": new},
        activity_summary=f"Story {model.story_id}: tags {old} → {new}",
    )
    return new
