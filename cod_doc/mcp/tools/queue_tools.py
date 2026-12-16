"""MCP tools: ``queue_list`` / ``queue_move`` — единая очередь работ (COR-033).

Профили ``standard`` / ``full``. ``queue_list`` — чтение, внесён в
``mcp/access_policy.READER_TOOLS``.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from cod_doc.mcp.tools._db import require_project_id, session_factory

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP


def register(mcp: FastMCP) -> None:
    @mcp.tool(name="queue_list")
    def queue_list(project: str, limit: int = 50) -> dict[str, Any]:
        """The project's single work queue: stories, RFC plans and support tasks.

        ``kind`` is ``story`` (status ready / in_progress / in_review), ``plan``
        (any plan with open tasks except ``stream``) or ``task`` (support work: in
        the ``stream`` plan and without a story). ``position`` starts at 1;
        ``blocked`` — there are open tasks and none can be taken. ``roadmap_get``
        orders tasks by this queue.

        ``transfer_hints`` names open tasks owned by a later story that an earlier
        story is blocked by. Advice only, nothing is moved. No tool re-links a task to
        another story yet (``story_link`` only adds a link).

        Returns ``{total, items, transfer_hints}``; ``limit`` cuts ``items``.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import queue_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            items = queue_service.items(session, project_id=project_id)
            hints = queue_service.transfer_hints(session, project_id=project_id)
        return {
            "total": len(items),
            "items": [asdict(i) for i in items[: max(limit, 0)]],
            "transfer_hints": [asdict(h) for h in hints],
        }

    @mcp.tool(name="queue_move")
    def queue_move(
        project: str,
        kind: str,
        ref: str,
        before: str | None = None,
        after: str | None = None,
        position: int | None = None,
        author: str = "mcp",
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Move one item of the work queue (see ``queue_list``).

        Pass exactly one target: ``before`` / ``after`` — another item as
        ``kind:ref`` (``story:US-014``, ``plan:auth-2026``, ``task:WRK-007``) — or
        ``position`` (from 1; past the end means last). Writes one revision on the
        item's entity and one ``queue.moved`` event; nothing when the item is already
        in place. An item outside the queue raises ``ValueError`` saying why.

        Returns the moved item with its new ``position``.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import queue_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            return asdict(
                queue_service.move(
                    session,
                    project_id=require_project_id(session, project),
                    kind=kind,
                    ref=ref,
                    author=author,
                    before=before,
                    after=after,
                    position=position,
                    reason=reason,
                )
            )
