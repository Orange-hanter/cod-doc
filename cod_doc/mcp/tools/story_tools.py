"""MCP tools: story.* — user story operations (COD-032)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, TypedDict

from cod_doc.domain.entities import (
    Priority,
    StoryLinkKind,
    StoryRelation,
    UserStoryStatus,
)
from cod_doc.mcp.tools._db import require_project_id, session_factory, story_to_dict
from cod_doc.mcp.tools._params import one_of
from cod_doc.services.persona_normalize import ApplySummaryPayload, DraftSummaryPayload
from cod_doc.services.serializers import (
    StoryDetailPayload,
    StoryPayload,
    StorySectionCountPayload,
    StorySectionMergePayload,
    StorySectionPayload,
)
from cod_doc.services.story_service import SetPersonasPayload, StoryCoveragePayload

# Рантайм-импорт: FastMCP строит JSON-схему тула из аннотаций, enum'ы дают
# в ней `enum` со значениями (RFC 39, фаза 0). В TYPE_CHECKING схема бы сломалась.

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP


class StoryCriterionPayload(TypedDict):
    story_id: str
    position: int
    criterion: str
    met: bool


class RemovedCriterionPayload(StoryCriterionPayload):
    removed: bool


class SupersededCriterionPayload(StoryCriterionPayload):
    superseded_by: str | None


class StoryLinkedPayload(TypedDict):
    story_id: str
    to_kind: StoryLinkKind
    to_ref: str
    relation: StoryRelation


class SectionDeletedPayload(TypedDict):
    deleted: StorySectionPayload


class SectionBriefPayload(TypedDict):
    key: str
    title: str
    position: int


class SectionAssignmentPayload(TypedDict):
    story_id: str
    section: SectionBriefPayload | None


class StoryTagsPayload(TypedDict):
    story_id: str
    tags: list[str]


class RoleMapDraftPayload(TypedDict):
    yaml: str
    summary: DraftSummaryPayload


class RoleMapApplyPayload(ApplySummaryPayload):
    dry_run: bool


def register(mcp: FastMCP) -> None:
    """Register story.* tools on the given FastMCP instance."""

    @mcp.tool(name="story_list")
    def story_list(project: str, persona: str | None = None) -> list[StoryPayload]:
        """List user stories for a project with roles (acted_by/concerns: [{key, title, kind}]).
        persona: key, title or alias from persona_list — only stories where that role acts
        or is the addressee; unknown name is an error with suggestions."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            stories = story_service.list_for_project(session, project_id, persona=persona)
            keys = story_service.section_keys(session, project_id)
            roles = story_service.role_labels(session, project_id=project_id, stories=stories)
        return [
            story_to_dict(
                s, roles[s.story_id], keys.get(s.section_id) if s.section_id is not None else None
            )
            for s in stories
        ]

    @mcp.tool(name="story_get")
    def story_get(project: str, story_id: str) -> StoryDetailPayload | None:
        """Get a story with its acceptance criteria, links, tags and roles
        (acted_by/concerns: [{key, title, kind}]). Returns null if not found."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            s = story_service.get(session, story_id, project_id=project_id)
            if s is None:
                return None
            acceptance = story_service.list_acceptance(session, story_id, project_id=project_id)
            links = story_service.list_links(session, story_id, project_id=project_id)
            tags = story_service.get_tags(session, project_id=project_id, story_id=story_id)
            roles = story_service.role_labels(session, project_id=project_id, stories=[s])
            section_key = None
            if s.section_id is not None:
                section_key = story_service.section_keys(session, project_id).get(s.section_id)

        return {
            **story_to_dict(s, roles[s.story_id], section_key),
            "tags": tags,
            "acceptance": [
                {
                    "position": a.position,
                    "criterion": a.criterion,
                    "met": a.met,
                    "superseded_by": a.superseded_by,
                }
                for a in acceptance
            ],
            "links": [
                {"to_kind": lk.to_kind, "to_ref": lk.to_ref, "relation": lk.relation}
                for lk in links
            ],
        }

    @mcp.tool(name="story_create")
    def story_create(
        project: str,
        story_id: str,
        narrative: str,
        priority: Priority,
        acted_by: list[str] | None = None,
        concerns: list[str] | None = None,
        status: UserStoryStatus = UserStoryStatus.DRAFT,
        acceptance: list[str] | None = None,
        section: str | None = None,
        author: str = "mcp",
        reason: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, object]:
        """Create a user story. story_id format: US-NNN (e.g. US-001).
        priority: critical|high|medium|low. status: draft|ready|deferred
        (other states are reached with story_update_status).
        acceptance: optional list of acceptance criteria strings.
        section: optional story-section key (see story_section_list); unknown
            key is an error, not a silently unsorted story.
        acted_by / concerns: roles (key, title or alias from persona_list) — who
            acts and in whose interest; unknown role is an error with suggestions,
            roles are not created here. A system-kind actor needs concerns.
            acted_by is required; an empty catalog is an error — create roles with
            persona_create first.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import SectionNotFoundError, StoryAlreadyExistsError
        from cod_doc.services.validation import ValidationError

        sf, _ = session_factory(project)
        try:
            with transactional(sf, commit=not dry_run) as session:
                project_id = require_project_id(session, project)
                s = story_service.create(
                    session,
                    project_id=project_id,
                    story_id=story_id,
                    acted_by=acted_by,
                    concerns=concerns,
                    narrative=narrative,
                    priority=Priority(priority),
                    author=author,
                    status=UserStoryStatus(status),
                    acceptance=acceptance or None,
                    section_key=section,
                    reason=reason,
                )
                roles = story_service.role_labels(session, project_id=project_id, stories=[s])
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc
        except StoryAlreadyExistsError:
            raise ValueError(f"Story '{story_id}' already exists.") from None
        except SectionNotFoundError:
            raise ValueError(f"Section '{section}' not found in {project}.") from None
        out: dict[str, object] = dict(story_to_dict(s, roles[s.story_id], section))
        if dry_run:
            out["dry_run"] = True
        return out

    @mcp.tool(name="story_update_status")
    def story_update_status(
        project: str,
        story_id: str,
        new_status: UserStoryStatus,
        author: str = "mcp",
        reason: str | None = None,
    ) -> StoryPayload:
        """Move a story along its path. Transitions (anything else is an error):
        draft → ready, deferred
        ready → in_progress, draft, deferred
        in_progress → in_review, ready, deferred
        in_review → accepted, in_progress
        accepted → delivered, in_progress
        delivered → accepted
        deferred → draft, ready
        ready = agreed, may be worked on; accepted = a human accepted the result:
        always refused here whatever the author (the web story page or the CLI does it).
        reason is required for in_review → in_progress, accepted → in_progress and
        delivered → accepted. Task checkout moves ready → in_progress by itself.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import StoryNotFoundError
        from cod_doc.services.story_status_machine import StoryStatusError

        # Автора называет сама модель, а токен — владельца, чей агент им пользуется:
        # ни то, ни другое не доказывает, что решает человек.
        if new_status == UserStoryStatus.ACCEPTED:
            raise StoryStatusError(
                "через MCP историю не принимают, каким бы ни был author: приёмка — решение "
                f"человека. Он принимает её на странице /p/{project}/stories/{story_id} или "
                f"командой cod-doc story status {story_id} accepted -p {project} "
                "--author human:<имя>. Если история согласована и её можно брать в работу, "
                "это `ready`"
            )

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                project_id = require_project_id(session, project)
                s = story_service.update_status(
                    session,
                    project_id=project_id,
                    story_id=story_id,
                    new_status=UserStoryStatus(new_status),
                    author=author,
                    reason=reason,
                )
                # Статус секцию не трогает, но ответ той же формы, что story_get.
                section_key = None
                if s.section_id is not None:
                    section_key = story_service.section_keys(session, project_id).get(s.section_id)
                roles = story_service.role_labels(session, project_id=project_id, stories=[s])
        except StoryNotFoundError:
            raise ValueError(f"Story '{story_id}' not found.") from None
        return story_to_dict(s, roles[s.story_id], section_key)

    @mcp.tool(name="story_add_criterion")
    def story_add_criterion(
        project: str,
        story_id: str,
        criterion: str,
        author: str = "mcp",
    ) -> StoryCriterionPayload:
        """Append an acceptance criterion to a story. Returns the new criterion with its position."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import StoryNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                ac = story_service.add_criterion(
                    session,
                    project_id=require_project_id(session, project),
                    story_id=story_id,
                    criterion=criterion,
                    author=author,
                )
        except StoryNotFoundError:
            raise ValueError(f"Story '{story_id}' not found.") from None
        return {
            "story_id": story_id,
            "position": ac.position,
            "criterion": ac.criterion,
            "met": ac.met,
        }

    @mcp.tool(name="story_link")
    def story_link(
        project: str,
        story_id: str,
        to_kind: StoryLinkKind,
        to_ref: str,
        relation: StoryRelation,
        author: str = "mcp",
    ) -> StoryLinkedPayload:
        """Link a story to a task, document, or module.
        to_kind: task | document | module.
        relation: implemented_by | specified_in | owned_by.
        to_ref: task_id / doc_key / module_id depending on to_kind.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import BrokenLinkError, StoryNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                lk = story_service.link(
                    session,
                    project_id=require_project_id(session, project),
                    story_id=story_id,
                    to_kind=StoryLinkKind(to_kind),
                    to_ref=to_ref,
                    relation=StoryRelation(relation),
                    author=author,
                )
        except StoryNotFoundError:
            raise ValueError(f"Story '{story_id}' not found.") from None
        except BrokenLinkError as exc:
            raise ValueError(str(exc)) from exc
        return {
            "story_id": story_id,
            "to_kind": lk.to_kind,
            "to_ref": lk.to_ref,
            "relation": lk.relation,
        }

    @mcp.tool(name="story_coverage")
    def story_coverage(project: str, story_id: str) -> StoryCoveragePayload:
        """Return derived coverage status for a story (task progress + acceptance met).
        status: ready | in_progress | ready_for_review (all tasks closed, all criteria
        met) are derived while the stored state is ready or in_progress; draft |
        deferred | in_review | accepted | delivered are returned as stored.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import StoryNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                cov = story_service.coverage(
                    session, story_id, project_id=require_project_id(session, project)
                )
        except StoryNotFoundError:
            raise ValueError(f"Story '{story_id}' not found.") from None
        return cov.to_payload()

    @mcp.tool(name="story_set_criterion_met")
    def story_set_criterion_met(
        project: str,
        story_id: str,
        position: int,
        met: bool = True,
        author: str = "mcp",
    ) -> StoryCriterionPayload:
        """Mark an acceptance criterion met (or unmet) by its position.

        Coverage reports `ready_for_review` once every criterion is met and every
        linked task is closed; acceptance itself is a human's story_update_status.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import AcceptanceNotFoundError, StoryNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                ac = story_service.set_criterion_met(
                    session,
                    project_id=require_project_id(session, project),
                    story_id=story_id,
                    position=position,
                    met=met,
                    author=author,
                )
        except StoryNotFoundError:
            raise ValueError(f"Story '{story_id}' not found.") from None
        except AcceptanceNotFoundError:
            raise ValueError(
                f"Story '{story_id}' has no acceptance criterion at position {position}."
            ) from None
        return {
            "story_id": story_id,
            "position": ac.position,
            "criterion": ac.criterion,
            "met": ac.met,
        }

    @mcp.tool(name="story_update_criterion")
    def story_update_criterion(
        project: str,
        story_id: str,
        position: int,
        criterion: str,
        author: str = "mcp",
        reason: str | None = None,
    ) -> StoryCriterionPayload:
        """Reword an acceptance criterion in place, addressed by its position.

        Position and `met` are kept: rewording does not revoke acceptance; if the
        meaning changed, unmark it with story_set_criterion_met(met=false).
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import AcceptanceNotFoundError, StoryNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                ac = story_service.update_criterion(
                    session,
                    project_id=require_project_id(session, project),
                    story_id=story_id,
                    position=position,
                    criterion=criterion,
                    author=author,
                    reason=reason,
                )
        except StoryNotFoundError:
            raise ValueError(f"Story '{story_id}' not found.") from None
        except AcceptanceNotFoundError:
            raise ValueError(
                f"Story '{story_id}' has no acceptance criterion at position {position}."
            ) from None
        return {
            "story_id": story_id,
            "position": ac.position,
            "criterion": ac.criterion,
            "met": ac.met,
        }

    @mcp.tool(name="story_remove_criterion")
    def story_remove_criterion(
        project: str,
        story_id: str,
        position: int,
        author: str = "mcp",
        reason: str | None = None,
    ) -> RemovedCriterionPayload:
        """Remove an acceptance criterion by its position; returns it as it was.

        Other criteria keep their positions (a position is an address that
        scenarios reference as `<story_id>#<position>`), so gaps are expected.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import AcceptanceNotFoundError, StoryNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                ac = story_service.remove_criterion(
                    session,
                    project_id=require_project_id(session, project),
                    story_id=story_id,
                    position=position,
                    author=author,
                    reason=reason,
                )
        except StoryNotFoundError:
            raise ValueError(f"Story '{story_id}' not found.") from None
        except AcceptanceNotFoundError:
            raise ValueError(
                f"Story '{story_id}' has no acceptance criterion at position {position}."
            ) from None
        return {
            "story_id": story_id,
            "position": ac.position,
            "criterion": ac.criterion,
            "met": ac.met,
            "removed": True,
        }

    @mcp.tool(name="story_supersede_criterion")
    def story_supersede_criterion(
        project: str,
        story_id: str,
        position: int,
        superseded_by: str | None,
        author: str = "mcp",
        reason: str | None = None,
    ) -> SupersededCriterionPayload:
        """Mark an acceptance criterion superseded, or put it back in force.

        superseded_by: `<story_id>#<position>` (the replacing criterion) or
        `<story_id>` (the story it moved to); it must exist in the project.
        null reinstates the criterion. A superseded criterion stays visible in
        story_get but leaves the story_coverage denominator, so it no longer
        blocks `ready_for_review`; its `met` flag is kept.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import AcceptanceNotFoundError, StoryNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                ac = story_service.set_criterion_superseded(
                    session,
                    project_id=require_project_id(session, project),
                    story_id=story_id,
                    position=position,
                    superseded_by=superseded_by,
                    author=author,
                    reason=reason,
                )
        except StoryNotFoundError as exc:
            raise ValueError(f"Story '{exc.args[0]}' not found.") from None
        except AcceptanceNotFoundError as exc:
            raise ValueError(f"No acceptance criterion {exc.args[0]}.") from None
        return {
            "story_id": story_id,
            "position": ac.position,
            "criterion": ac.criterion,
            "met": ac.met,
            "superseded_by": ac.superseded_by,
        }

    @mcp.tool(name="story_section_list")
    def story_section_list(project: str) -> list[StorySectionCountPayload]:
        """List story sections (product modules): title, boundaries (responsibility,
        out_of_scope, spec_doc_key) and how many stories each holds."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.serializers import story_section_to_dict

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            sections = story_service.list_sections(session, project_id)
            all_stories = story_service.list_for_project(session, project_id)

        counts: dict[int | None, int] = {}
        for st in all_stories:
            counts[st.section_id] = counts.get(st.section_id, 0) + 1
        return [
            {**story_section_to_dict(sec), "stories": counts.get(sec.row_id, 0)} for sec in sections
        ]

    @mcp.tool(name="story_section_create")
    def story_section_create(
        project: str,
        key: str,
        title: str,
        position: int | None = None,
        author: str = "mcp",
        responsibility: str | None = None,
        out_of_scope: str | None = None,
        spec_doc_key: str | None = None,
    ) -> StorySectionPayload:
        """Create a story section (product module).

        key: slug of lowercase letters, digits and dashes (e.g. 'module-1').
        position: display order; defaults to the end of the list.
        responsibility / out_of_scope: what the module is and is not responsible for.
        spec_doc_key: document describing its current behaviour.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.doc_errors import DocumentNotFoundError
        from cod_doc.services.serializers import story_section_to_dict
        from cod_doc.services.story_service import SectionAlreadyExistsError
        from cod_doc.services.validation import ValidationError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                project_id = require_project_id(session, project)
                sec = story_service.create_section(
                    session,
                    project_id=project_id,
                    key=key,
                    title=title,
                    position=position,
                    responsibility=responsibility,
                    out_of_scope=out_of_scope,
                    spec_doc_key=spec_doc_key,
                    author=author,
                )
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc
        except SectionAlreadyExistsError:
            raise ValueError(f"Section '{key}' already exists in {project}.") from None
        except DocumentNotFoundError:
            raise ValueError(f"Document '{spec_doc_key}' not found in {project}.") from None
        return story_section_to_dict(sec)

    @mcp.tool(name="story_section_update")
    def story_section_update(
        project: str,
        key: str,
        title: str | None = None,
        responsibility: str | None = None,
        out_of_scope: str | None = None,
        spec_doc_key: str | None = None,
        author: str = "mcp",
        reason: str | None = None,
    ) -> StorySectionPayload:
        """Update a story section (product module): title and boundaries. key is immutable.

        Omitted field = unchanged; empty string = clear (title can't be cleared).
        responsibility / out_of_scope: what the module is and is not responsible for.
        spec_doc_key: document describing its current behaviour.
        Same values again write nothing.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.doc_errors import DocumentNotFoundError
        from cod_doc.services.serializers import story_section_to_dict
        from cod_doc.services.story_service import SectionNotFoundError
        from cod_doc.services.validation import ValidationError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                sec = story_service.update_section(
                    session,
                    project_id=require_project_id(session, project),
                    key=key,
                    title=... if title is None else title,
                    responsibility=... if responsibility is None else responsibility,
                    out_of_scope=... if out_of_scope is None else out_of_scope,
                    spec_doc_key=... if spec_doc_key is None else spec_doc_key,
                    author=author,
                    reason=reason,
                )
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc
        except SectionNotFoundError:
            raise ValueError(f"Section '{key}' not found in {project}.") from None
        except DocumentNotFoundError:
            raise ValueError(f"Document '{spec_doc_key}' not found in {project}.") from None
        return story_section_to_dict(sec)

    @mcp.tool(name="story_section_merge")
    def story_section_merge(
        project: str,
        source_key: str,
        target_key: str,
        author: str = "mcp",
        reason: str | None = None,
    ) -> StorySectionMergePayload:
        """Merge one story section (product module) into another: every story of source
        moves to target, then source is deleted.

        Target boundaries are not changed. Returns {target, source, moved_story_ids};
        source carries the deleted module's title and boundaries — move what is still
        needed with story_section_update.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.serializers import story_section_to_dict
        from cod_doc.services.story_service import SectionNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                merged = story_service.merge_sections(
                    session,
                    project_id=require_project_id(session, project),
                    source_key=source_key,
                    target_key=target_key,
                    author=author,
                    reason=reason,
                )
        except SectionNotFoundError as exc:
            raise ValueError(f"Section '{exc.args[0]}' not found in {project}.") from None
        return {
            "target": story_section_to_dict(merged.target),
            "source": story_section_to_dict(merged.source),
            "moved_story_ids": merged.moved_story_ids,
        }

    @mcp.tool(name="story_section_delete")
    def story_section_delete(
        project: str, key: str, author: str = "mcp", reason: str | None = None
    ) -> SectionDeletedPayload:
        """Delete an empty story section (product module).

        A module that still holds stories, or tasks in its section of the
        `stream` plan, is refused with their count: use story_section_merge,
        story_set_section or task_move_to_section first.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.serializers import story_section_to_dict
        from cod_doc.services.story_service import SectionNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                sec = story_service.delete_section(
                    session,
                    project_id=require_project_id(session, project),
                    key=key,
                    author=author,
                    reason=reason,
                )
        except SectionNotFoundError:
            raise ValueError(f"Section '{key}' not found in {project}.") from None
        return {"deleted": story_section_to_dict(sec)}

    @mcp.tool(name="story_set_section")
    def story_set_section(
        project: str,
        story_id: str,
        key: str | None = None,
        author: str = "mcp",
    ) -> SectionAssignmentPayload:
        """Assign a story to a section (product module). Pass key=null to detach it.

        The story's tasks in the `stream` plan move to the new module's section;
        detaching leaves them, and tasks of ordinary plans never move.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import SectionNotFoundError, StoryNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                sec = story_service.assign_section(
                    session,
                    project_id=require_project_id(session, project),
                    story_id=story_id,
                    key=key,
                    author=author,
                )
                result: SectionBriefPayload | None = (
                    {"key": sec.key, "title": sec.title, "position": sec.position}
                    if sec is not None
                    else None
                )
        except StoryNotFoundError:
            raise ValueError(f"Story '{story_id}' not found.") from None
        except SectionNotFoundError:
            raise ValueError(f"Section '{key}' not found in {project}.") from None
        return {"story_id": story_id, "section": result}

    @mcp.tool(name="story_tag_set")
    def story_tag_set(
        project: str,
        story_id: str,
        tags: list[str],
        author: str = "mcp",
    ) -> StoryTagsPayload:
        """Replace a story's tags (RFC 42 §3.3): market and legal form, e.g. market:ru,
        legal:ip-npd-usn. Tags are stripped and lowercased; 1–64 chars of [a-z0-9:_.-].
        tags=[] clears them. Same set again writes nothing."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import StoryNotFoundError
        from cod_doc.services.validation import ValidationError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                result = story_service.set_tags(
                    session,
                    project_id=require_project_id(session, project),
                    story_id=story_id,
                    tags=tags,
                    author=author,
                )
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc
        except StoryNotFoundError:
            raise ValueError(f"Story '{story_id}' not found.") from None
        return {"story_id": story_id, "tags": result}

    @mcp.tool(name="story_set_personas")
    def story_set_personas(
        project: str,
        story_id: str,
        acted_by: list[str],
        concerns: list[str] | None = None,
        author: str = "mcp",
    ) -> SetPersonasPayload:
        """Replace a story's roles (RFC 42 §3.2): acted_by — who acts (at least one),
        concerns — in whose interest. Names are keys, titles or aliases from persona_list;
        unknown name is an error with suggestions. A role can't be in both sets; a
        system-kind actor needs concerns. Same sets again write nothing (changed=false)."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_service
        from cod_doc.services.story_service import StoryNotFoundError

        sf, _ = session_factory(project)
        try:
            with transactional(sf) as session:
                return story_service.set_personas(
                    session,
                    project_id=require_project_id(session, project),
                    story_id=story_id,
                    acted_by=acted_by,
                    concerns=concerns or [],
                    author=author,
                )
        except StoryNotFoundError:
            raise ValueError(f"Story '{story_id}' not found.") from None

    @mcp.tool(name="story_persona_normalize")
    def story_persona_normalize(
        project: str,
        mode: Annotated[str, one_of(["draft"])] = "draft",
        config_yaml: str | None = None,
    ) -> RoleMapDraftPayload:
        """Draft the role map (RFC 42 §4.1): one row per distinct actor set (titles from
        acted_by edges; the legacy persona text is gone since PER-015) with
        proposed acted_by/concerns/tags, system-rule rewrites and unresolved rows. Read-only.
        config_yaml — a previous map file: its personas/qualifiers/flags/beneficiaries are
        reused. Returns {yaml, summary: {rows, stories, review, unresolved}}. mode: draft only;
        writing the reviewed map is story_persona_apply."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import persona_normalize

        if mode != "draft":
            raise ValueError(
                f"mode={mode!r}: поддерживается только 'draft'; запись — тул story_persona_apply"
            )
        try:
            config = persona_normalize.load_config(config_yaml) if config_yaml else None
        except persona_normalize.NormalizeError as exc:
            raise ValueError(str(exc)) from None
        sf, _ = session_factory(project)
        with transactional(sf) as session:
            result = persona_normalize.draft(session, require_project_id(session, project), config)
        return {"yaml": persona_normalize.render(result), "summary": result.summary}

    @mcp.tool(name="story_persona_apply")
    def story_persona_apply(
        project: str, map_yaml: str, dry_run: bool = False, author: str = "mcp"
    ) -> RoleMapApplyPayload:
        """Write a reviewed role map (RFC 42 §4.1) from story_persona_normalize: catalog
        (personas: create missing, align title/kind/aliases — aliases replace the list,
        description kept), system-rule narrative rewrites, acted_by/concerns edges and tags
        (market:/legal: replaced by the file's, other tags kept). One transaction per project:
        any error rolls back everything and names the story. unresolved rows/stories are not
        written and are returned. dry_run runs and rolls back with the same summary. Same file
        again writes nothing. Returns {personas_created, personas_updated, stories_changed,
        stories_skipped, unresolved: [{story_id, reason}], rewritten, tags_set, dry_run}."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import persona_normalize

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            summary = persona_normalize.apply(
                session, require_project_id(session, project), map_yaml, author, dry_run=dry_run
            )
        return {**summary, "dry_run": dry_run}
