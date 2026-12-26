"""MCP tools: story_verification.* — проверка истории человеком, только чтение (COR-046).

Подтвердить сценарий и записать результат прогона может только человек, а автора в MCP
называет сам вызывающий, поэтому записи здесь нет ни с каким ``author`` — как и приёмки
истории. Пишут CLI (``cod-doc scenario confirm``, ``cod-doc scenario run``) и веб.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from cod_doc.mcp.tools._db import require_project_id, session_factory
from cod_doc.services.story_verification_service import (
    VerificationPayload,
    VerificationSummaryPayload,
)

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP


class UnverifiedPayload(TypedDict):
    total: int
    stories: list[VerificationSummaryPayload]


def register(mcp: FastMCP) -> None:
    """Register story_verification.* tools on the given FastMCP instance."""

    @mcp.tool(name="story_verification_get")
    def story_verification_get(project: str, story_id: str) -> VerificationPayload:
        """How far a human has verified a story through its scenarios (read-only).

        Counters: ``confirmed`` (a human stands behind the current text), then the
        last human result — ``passed`` | ``failed`` | ``outdated`` (got on an older
        text) | ``unchecked``. ``criteria_without_scenario`` — positions of live
        criteria nothing verifies. ``verified`` — none of those, and every scenario
        is confirmed and passed. ``scenarios`` — each with its confirmation and last
        result; ``runs`` — every walkthrough, newest first.

        Confirming and recording results is a human's job and has no MCP tool:
        `cod-doc scenario confirm`, `cod-doc scenario run`. This is not test
        evidence (`structure_scenarios`).
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_verification_service as verification

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            return verification.verification_to_dict(
                verification.get(session, project_id=project_id, story_id=story_id),
                verification.runs(session, project_id=project_id, story_id=story_id),
            )

    @mcp.tool(name="story_verification_list")
    def story_verification_list(project: str, limit: int = 50) -> UnverifiedPayload:
        """Stories a human has not verified yet, grouped by module order.

        Drafts and deferred stories are left out. ``total`` counts all of them,
        ``stories`` holds the first ``limit`` with the counters of
        `story_verification_get`.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import story_verification_service as verification

        if limit < 1:
            raise ValueError(f"limit: {limit}, нужно не меньше 1")
        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            rows = verification.unverified(session, project_id=project_id)
            return {
                "total": len(rows),
                "stories": [verification.summary_to_dict(v) for v in rows[:limit]],
            }

    @mcp.tool(name="story_verification_versions")
    def story_verification_versions(project: str) -> list[str]:
        """Version tags of the project's repository, newest first (read-only).

        Taken from the project's ``repo_url``, else from the git checkout in its
        folder; empty when neither has version-like tags. The verification screen
        preselects the first one.
        """
        from cod_doc.services import release_tags

        _, entry = session_factory(project)
        return release_tags.version_tags(entry.root, entry.repo_url)
