"""MCP tools: persona_* — справочник ролей проекта (RFC 42 §3.4, PER-005).

Роли — исполнители и адресаты историй (``story_set_personas``). Видимость —
standard/full, как у story_*; ``persona_list``/``persona_get`` пускают reader'а
(``mcp/access_policy.READER_TOOLS``). Activity events пишет ``persona_service``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cod_doc.mcp.tools._db import require_project_id, session_factory

if TYPE_CHECKING:
    from collections.abc import Callable

    from mcp.server.fastmcp import FastMCP
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def _write[T](project: str, fn: Callable[[Session, ProjectId], T]) -> T:
    """Транзакция записи; ошибка роли — ValueError с сообщением сервиса."""
    from cod_doc.infra.db import transactional
    from cod_doc.services.persona_errors import PersonaNotFoundError

    sf, _ = session_factory(project)
    try:
        with transactional(sf) as session:
            return fn(session, require_project_id(session, project))
    except PersonaNotFoundError as exc:
        raise ValueError(str(exc)) from None


def _rows(project: str) -> list[dict[str, Any]]:
    from cod_doc.infra.db import transactional
    from cod_doc.services import persona_service
    from cod_doc.services.serializers import persona_to_dict

    sf, _ = session_factory(project)
    with transactional(sf) as session:
        rows = persona_service.list_for_project(session, require_project_id(session, project))
        return [persona_to_dict(r.persona, r.story_count) for r in rows]


def register(mcp: FastMCP) -> None:
    """Register persona_* tools on the given FastMCP instance."""

    @mcp.tool(name="persona_list")
    def persona_list(project: str) -> list[dict[str, Any]]:
        """List the project's roles by title with story_count (stories with any edge to the role)."""
        return _rows(project)

    @mcp.tool(name="persona_get")
    def persona_get(project: str, key: str) -> dict[str, Any] | None:
        """Get a role by key with its story_count. Returns null if not found."""
        return next((r for r in _rows(project) if r["key"] == key), None)

    @mcp.tool(name="persona_create")
    def persona_create(
        project: str,
        key: str,
        title: str,
        kind: str = "human",
        aliases: list[str] | None = None,
        description: str | None = None,
        author: str = "mcp",
    ) -> dict[str, Any]:
        """Create a role. key: [a-z0-9-], 1–64 chars. kind: human|internal|system|everyone
        (one everyone per project). Title and aliases must not clash with other roles."""
        from cod_doc.services import persona_service
        from cod_doc.services.serializers import persona_to_dict

        return _write(
            project,
            lambda s, pid: persona_to_dict(
                persona_service.create(
                    s,
                    project_id=pid,
                    key=key,
                    title=title,
                    kind=kind,
                    aliases=aliases or [],
                    description=description,
                    author=author,
                )
            ),
        )

    @mcp.tool(name="persona_update")
    def persona_update(
        project: str,
        key: str,
        title: str | None = None,
        kind: str | None = None,
        aliases: list[str] | None = None,
        description: str | None = None,
        author: str = "mcp",
    ) -> dict[str, Any]:
        """Change the given fields of a role; aliases replaces the list, description="" clears it."""
        from cod_doc.services import persona_service
        from cod_doc.services.serializers import persona_to_dict

        return _write(
            project,
            lambda s, pid: persona_to_dict(
                persona_service.update(
                    s,
                    project_id=pid,
                    key=key,
                    title=title,
                    kind=kind,
                    aliases=aliases,
                    description=description,
                    author=author,
                )
            ),
        )

    @mcp.tool(name="persona_merge")
    def persona_merge(project: str, src: str, dst: str, author: str = "mcp") -> dict[str, Any]:
        """Merge role src into dst: src's story edges move to dst, src's title and aliases
        become dst's aliases, src is deleted."""
        from cod_doc.services import persona_service
        from cod_doc.services.serializers import persona_to_dict

        return _write(
            project,
            lambda s, pid: persona_to_dict(
                persona_service.merge(s, project_id=pid, src_key=src, dst_key=dst, author=author)
            ),
        )

    @mcp.tool(name="persona_delete")
    def persona_delete(project: str, key: str, author: str = "mcp") -> dict[str, Any]:
        """Delete a role without edges; a role still used by stories is merged instead."""
        from cod_doc.services import persona_service

        _write(
            project,
            lambda s, pid: persona_service.delete(s, project_id=pid, key=key, author=author),
        )
        return {"key": key, "deleted": True}
