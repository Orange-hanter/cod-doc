"""Shared helpers used by multiple page handlers."""

from __future__ import annotations

from typing import TYPE_CHECKING

# Re-export: гварда переехала в общий API-слой (ADO-035), чтобы её мог
# использовать и REST-роутер (PATCH /api/config), не только web-страницы.
from cod_doc.api.deps import ensure_loopback_client

if TYPE_CHECKING:
    from collections.abc import Mapping

    from cod_doc.services.doc_privacy import DocRefusal

__all__ = ["closed_note", "ensure_loopback_client"]

_CLOSED_SHOWN = 20


def closed_note(closed: Mapping[str, DocRefusal]) -> str:
    """Хвост уведомления: что не ушло модели и почему; пусто — если закрытых нет."""
    if not closed:
        return ""
    named = ", ".join(f"{name} ({why})" for name, why in list(closed.items())[:_CLOSED_SHOWN])
    rest = len(closed) - _CLOSED_SHOWN
    return f" Не отправлено модели: {named}" + (f" и ещё {rest}." if rest > 0 else ".")


def _masked_api_key(key: str) -> str:
    """Show only the last 4 chars; «sk-test1234» → «…1234»."""
    if not key:
        return ""
    if len(key) <= 4:
        return "…" * len(key)
    return "…" + key[-4:]


def _preview(text: str | None, max_lines: int) -> tuple[str | None, bool]:
    if text is None:
        return None, False
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return text, False
    return "\n".join(lines[:max_lines]), True


MASTER_PREVIEW_LINES = 80
