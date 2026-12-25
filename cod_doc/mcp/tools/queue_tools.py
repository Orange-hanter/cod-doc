"""MCP tools: ``queue_list`` / ``queue_move`` — единая очередь работ (COR-033).

Профили ``standard`` / ``full``. ``queue_list`` — чтение, внесён в
``mcp/access_policy.READER_TOOLS``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, TypedDict

from cod_doc.domain.roadmap import QueueItemKind
from cod_doc.mcp.tools._db import require_project_id, session_factory
from cod_doc.mcp.tools._params import one_of
from cod_doc.services.queue_service import QueueItemPayload, TransferHintPayload

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP


class QueueListPayload(TypedDict):
    total: int
    items: list[QueueItemPayload]
    transfer_hints: list[TransferHintPayload]


def register(mcp: FastMCP) -> None:
    @mcp.tool(name="queue_list")
    def queue_list(project: str, limit: int = 50) -> QueueListPayload:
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
            "items": [queue_service.item_to_payload(i) for i in items[: max(limit, 0)]],
            "transfer_hints": [queue_service.hint_to_payload(h) for h in hints],
        }

    @mcp.tool(name="queue_move")
    def queue_move(
        project: str,
        kind: Annotated[str, one_of(QueueItemKind)],
        ref: str,
        before: str | None = None,
        after: str | None = None,
        position: int | None = None,
        author: str = "mcp",
        reason: str | None = None,
    ) -> QueueItemPayload:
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
            return queue_service.item_to_payload(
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
