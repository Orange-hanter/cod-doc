"""Сниппет полнотекстового поиска как безопасная разметка (WUI-006).

``search_service.search`` отдаёт кусок исходного текста, где совпадения
обёрнуты в ``<mark>``. Текст — описание задачи или тело документа, то есть
markdown с сырым HTML: вставленный как есть, он исполнил бы чужой
``<img onerror=…>`` у каждого, кто откроет поиск, а оборванный посреди тега
кусок ломал бы вёрстку. Экранируем всё, затем возвращаем только подсветку.
"""

from __future__ import annotations

import html

from markupsafe import Markup

_MARK_OPEN = "&lt;mark&gt;"
_MARK_CLOSE = "&lt;/mark&gt;"


def fts_snippet(raw: str | None) -> Markup:
    """Сниппет, где живы только ``<mark>``; всё остальное экранировано."""
    escaped = html.escape(raw or "", quote=False)
    # Безопасно: строка экранирована целиком строкой выше.
    return Markup(escaped.replace(_MARK_OPEN, "<mark>").replace(_MARK_CLOSE, "</mark>"))


def diff_lines(diff: str) -> list[dict[str, str]]:
    """Строки diff с видом для подсветки: add / del / ctx (текст экранирует шаблон).

    Заголовки ``---``/``+++`` идут первыми и подсвечиваются как контекст; строку тела,
    начинающуюся с ``++``/``--``, отличает то, что она стоит после первого ``@@``.
    """
    lines: list[dict[str, str]] = []
    in_hunk = False
    for line in diff.splitlines():
        in_hunk = in_hunk or line.startswith("@@")
        header = not in_hunk and line.startswith(("---", "+++"))
        kind = (
            "ctx"
            if header
            else "add"
            if line.startswith("+")
            else "del"
            if line.startswith("-")
            else "ctx"
        )
        lines.append({"kind": kind, "text": line})
    return lines
