"""MCP tools: milestone_* — вехи проекта (RFC 43 §8.7, COR-040).

Видимость — standard/full; ``milestone_list`` пускает reader'а
(``mcp/access_policy.READER_TOOLS``). Ревизии и события пишет ``milestone_service``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, TypedDict

from cod_doc.domain.entities import MilestoneHorizon
from cod_doc.mcp.tools._db import require_project_id, session_factory
from cod_doc.services.milestone_service import MilestonePayload

if TYPE_CHECKING:
    from collections.abc import Callable

    from mcp.server.fastmcp import FastMCP
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


class MilestoneDeletedPayload(TypedDict):
    key: str
    deleted: bool


def _run[T](project: str, fn: Callable[[Session, ProjectId], T]) -> T:
    """Транзакция проекта; «не найдена» — ValueError с сообщением сервиса."""
    from cod_doc.infra.db import transactional
    from cod_doc.services.milestone_service import MilestoneNotFoundError

    sf, _ = session_factory(project)
    try:
        with transactional(sf) as session:
            return fn(session, require_project_id(session, project))
    except MilestoneNotFoundError as exc:
        raise ValueError(str(exc)) from None


def register(mcp: FastMCP) -> None:
    """Register milestone_* tools on the given FastMCP instance."""

    @mcp.tool(name="milestone_list")
    def milestone_list(project: str) -> list[MilestonePayload]:
        """Milestones by horizon (now, next, later) with their contents and state.

        A milestone has no date. ``reached`` is derived: every required item is
        done — a story is ``delivered``, a plan section has all tasks closed.
        ``done``/``total`` count required items; ``reached_at`` is null when the
        moment was not recorded. The forecast is in ``timeline_get``.
        """
        from cod_doc.services import milestone_service

        return _run(project, milestone_service.list_for_project)

    @mcp.tool(name="milestone_create")
    def milestone_create(
        project: str,
        key: str,
        title: str,
        horizon: MilestoneHorizon,
        description: str | None = None,
        required: list[str] | None = None,
        optional: list[str] | None = None,
        author: str = "mcp",
    ) -> MilestonePayload:
        """Create a milestone — an outcome made of several stories.

        ``key``: [a-z0-9-]. ``title`` names the outcome. ``required`` decides
        when the milestone is reached, ``optional`` does not. Items:
        ``US-001`` or ``plan_section:<plan>#<letter>`` for work without stories.
        """
        from cod_doc.services import milestone_service

        return _run(
            project,
            lambda s, pid: milestone_service.create(
                s,
                project_id=pid,
                key=key,
                title=title,
                horizon=horizon,
                description=description,
                required=required or [],
                optional=optional or [],
                author=author,
            ),
        )

    @mcp.tool(name="milestone_update")
    def milestone_update(
        project: str,
        key: str,
        title: str | None = None,
        horizon: MilestoneHorizon | None = None,
        description: str | None = None,
        required: list[str] | None = None,
        optional: list[str] | None = None,
        author: str = "mcp",
    ) -> MilestonePayload:
        """Change the given fields of a milestone; omitted = keep.

        ``required`` and ``optional`` replace the whole set (``[]`` clears it);
        an item named in one leaves the other. ``description=""`` clears it.
        """
        from cod_doc.services import milestone_service

        return _run(
            project,
            lambda s, pid: milestone_service.update(
                s,
                project_id=pid,
                key=key,
                title=title,
                horizon=horizon,
                description=description,
                required=required,
                optional=optional,
                author=author,
            ),
        )

    @mcp.tool(name="milestone_delete")
    def milestone_delete(project: str, key: str, author: str = "mcp") -> MilestoneDeletedPayload:
        """Delete a milestone; its stories and plan sections stay."""
        from cod_doc.services import milestone_service

        _run(
            project,
            lambda s, pid: milestone_service.delete(s, project_id=pid, key=key, author=author),
        )
        return {"key": key, "deleted": True}
