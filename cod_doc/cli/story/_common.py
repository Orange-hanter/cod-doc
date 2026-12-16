"""Shared session/project helpers + status icons for `story` cmds."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING

from rich.console import Console

from cod_doc.logging_config import get_logger

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.config import Config

console = Console()
log = get_logger("cli.story")

_STATUS_ICON = {
    "draft": "✏️",
    "ready": "🟢",
    "in_progress": "🔵",
    "ready_for_review": "🟡",  # только у покрытия (`CoverageStatus`)
    "in_review": "👀",
    "accepted": "✅",
    "delivered": "🚀",
    "deferred": "⏸️",
}


def _make_session(project_name: str, cfg: Config) -> sessionmaker[Session]:
    from cod_doc.infra.db import db_for_entry

    entry = cfg.get_project(project_name)
    if not entry:
        console.print(f"[red]Project not found: {project_name}[/red]")
        sys.exit(1)
    factory, _engine = db_for_entry(entry)
    return factory
