"""MCP tools: release_* — что и когда выкатили (RFC 43 §8.5, COR-054).

Видимость — standard/full; ``release_list`` пускает reader'а
(``mcp/access_policy.READER_TOOLS``). Ревизии и события пишет ``release_service``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from cod_doc.mcp.tools._db import require_project_id, session_factory
from cod_doc.services.release_service import ReleasePayload

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP


class ReleaseDeletedPayload(TypedDict):
    version: str
    deleted: bool


def register(mcp: FastMCP) -> None:
    """Register release_* tools on the given FastMCP instance."""

    @mcp.tool(name="release_list")
    def release_list(project: str, limit: int = 50) -> list[ReleasePayload]:
        """Releases of the project, latest first, with what each one shipped.

        A release is a rollout that already happened: it has no planned date.
        ``ships`` holds ``story:<id>`` / ``task:<id>``; the reverse question —
        which release shipped a task — is ``relations(ref="task:<id>")``.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import release_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            return release_service.list_for_project(
                session, require_project_id(session, project), limit=limit
            )

    @mcp.tool(name="release_record")
    def release_record(
        project: str,
        version: str,
        released_at: str,
        summary: str | None = None,
        url: str | None = None,
        ships: list[str] | None = None,
        author: str = "mcp",
    ) -> ReleasePayload:
        """Record a rollout: version, when it went live, what it shipped.

        Recording the same version again updates it (``1.12.0`` and ``v1.12.0``
        are one release). ``released_at``: ISO-8601, UTC when no offset is
        given; a future date is an error. ``ships`` is the whole set —
        ``["COR-013", "story:US-064"]``, an ID without a kind is looked up among
        tasks and stories; omitted = keep, ``[]`` = clear. The same for
        ``summary`` and ``url`` with ``""``.
        """
        from datetime import datetime

        from cod_doc.infra.db import transactional
        from cod_doc.services import release_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            return release_service.record(
                session,
                project_id=require_project_id(session, project),
                version=version,
                released_at=datetime.fromisoformat(released_at),
                summary=summary,
                url=url,
                ships=ships,
                author=author,
            )

    @mcp.tool(name="release_delete")
    def release_delete(project: str, version: str, author: str = "mcp") -> ReleaseDeletedPayload:
        """Delete a release recorded by mistake; stories and tasks it shipped stay."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import release_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            try:
                release_service.delete(
                    session,
                    project_id=require_project_id(session, project),
                    version=version,
                    author=author,
                )
            except release_service.ReleaseNotFoundError as exc:
                raise ValueError(str(exc)) from None
        return {"version": version, "deleted": True}
