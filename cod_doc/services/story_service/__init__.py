"""StoryService — write/read paths for user stories.

COD-014. Implements [capability/user-stories-graph.md].

Public API:
- `create` — story + optional initial acceptance criteria; STORY revision.
- `get` / `list_for_project` / `list_acceptance` / `list_links` / `list_tasks`.
- `update_status` — set story.status; supports optimistic concurrency.
- `set_narrative` — replace the narrative (PER-007, role normalizer rewrites).
- `add_criterion` / `update_criterion` / `remove_criterion` / `set_criterion_met` /
  `set_criterion_superseded` — manage acceptance criteria.
- `create_section` / `list_sections` / `get_section` / `assign_section` —
  реестр продуктовых модулей и привязка истории к секции (ADO-143).
- `update_section` / `merge_sections` / `delete_section` — границы модуля,
  слияние и удаление пустого (COR-030).
- `link` — attach story to task / document / module with a relation kind;
  hard-errors on broken refs and de-dupes existing edges.
- `set_personas` / `get_personas` / `personas_by_story` / `role_labels` — исполнители (acted_by) и адресаты (concerns) истории с
  инвариантами RFC 42 §3.2/§3.6 (PER-003).
- `set_tags` / `get_tags` / `tags_by_story` — теги истории (рынок, юрформа) в ``story_tag``
  (RFC 42 §3.3, PER-004).
- `coverage` — derived `CoverageStatus` from acceptance + linked task progress.

All mutations use `entity_kind=STORY` for revisions; diffs are JSON-patch
fragments with an `op` discriminator.

Caller owns the transaction.
"""

from __future__ import annotations

from cod_doc.services.serializers import StoryRoles

from ._types import (
    AcceptanceNotFoundError,
    BrokenLinkError,
    CoverageStatus,
    SectionAlreadyExistsError,
    SectionHasStoriesError,
    SectionMerge,
    SectionNotFoundError,
    StoryAlreadyExistsError,
    StoryCoverage,
    StoryCoveragePayload,
    StoryNotFoundError,
    StoryPersonasError,
)
from .acceptance import (
    add_criterion,
    next_position,
    remove_criterion,
    set_criterion_met,
    set_criterion_superseded,
    update_criterion,
)
from .coverage import coverage
from .crud import (
    create,
    get,
    list_acceptance,
    list_for_project,
    list_links,
    list_tasks,
    next_story_id,
    require_scenarios_pass,
    set_narrative,
    update_status,
)
from .links import link
from .personas import (
    PersonaSetsPayload,
    SetPersonasPayload,
    get_personas,
    personas_by_story,
    role_labels,
    set_personas,
)
from .sections import (
    assign_section,
    create_section,
    delete_section,
    get_section,
    get_section_by_id,
    list_sections,
    merge_sections,
    section_keys,
    sections_by_id,
    update_section,
)
from .tags import get_tags, set_tags, tags_by_story

__all__ = [
    "AcceptanceNotFoundError",
    "BrokenLinkError",
    "CoverageStatus",
    "PersonaSetsPayload",
    "SectionAlreadyExistsError",
    "SectionHasStoriesError",
    "SectionMerge",
    "SectionNotFoundError",
    "SetPersonasPayload",
    "StoryAlreadyExistsError",
    "StoryCoverage",
    "StoryCoveragePayload",
    "StoryNotFoundError",
    "StoryPersonasError",
    "StoryRoles",
    "add_criterion",
    "assign_section",
    "coverage",
    "create",
    "create_section",
    "delete_section",
    "get",
    "get_personas",
    "get_section",
    "get_section_by_id",
    "get_tags",
    "link",
    "list_acceptance",
    "list_for_project",
    "list_links",
    "list_sections",
    "list_tasks",
    "merge_sections",
    "next_position",
    "next_story_id",
    "personas_by_story",
    "remove_criterion",
    "require_scenarios_pass",
    "role_labels",
    "section_keys",
    "sections_by_id",
    "set_criterion_met",
    "set_criterion_superseded",
    "set_narrative",
    "set_personas",
    "set_tags",
    "tags_by_story",
    "update_criterion",
    "update_section",
    "update_status",
]
