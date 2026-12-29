"""Текст сценария для показа (COR-051): markdown, живые ссылки, команды с кнопкой копирования.

Один путь для экрана проверки и карточки сценария. Экранирование — в ``markdown``: здесь
переписывается уже готовый HTML.
"""

from __future__ import annotations

import html
import re
from typing import TYPE_CHECKING, TypedDict

from cod_doc.api.web.markdown import render_inline, render_markdown
from cod_doc.api.web.prose_links import ProseLinks
from cod_doc.config import Config
from cod_doc.domain.ids import ProjectId

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlalchemy.orm import Session

    from cod_doc.config import ProjectEntry

#: Код с пробелом — команда, её переносят в терминал; одиночное слово копировать незачем.
_COMMAND = re.compile(r"<code>([^<]*\s[^<]*)</code>")
_EXTERNAL = re.compile(r'<a href="(https?://[^"]*)"( title="[^"]*")?>')


def _command(m: re.Match[str]) -> str:
    text = html.escape(html.unescape(m.group(1)), quote=True)
    return (
        f'<span class="l-command">{m.group(0)}<button type="button" class="l-copy l-command-copy" '
        f'data-copy="{text}" aria-label="Скопировать команду">копировать</button></span>'
    )


class ScenarioHtml(TypedDict):
    preconditions: str
    steps: list[str]
    expected: str
    notes: str


def scenario_html(
    session: Session,
    project_id: ProjectId,
    entry: ProjectEntry,
    *,
    preconditions: str | None,
    steps: Sequence[str],
    expected: str | None,
    notes: str | None = None,
) -> ScenarioHtml:
    """HTML полей сценария: ``preconditions``, ``steps`` (список), ``expected``, ``notes``.

    Кнопка копирования — у команд в предусловиях и шагах: в ожидаемом результате код —
    то, что должно быть на экране, выполнять его не нужно.
    """
    links = ProseLinks.build(
        session,
        project_id,
        slug=entry.name,
        repo_url=Config.project_repo_url(entry.name),
        root=entry.root,
        texts=(preconditions, *steps, expected, notes),
    )

    def finish(rendered: str) -> str:
        # Внешняя страница — в новой вкладке: проход остаётся открытым на том же шаге.
        return links.apply(
            _EXTERNAL.sub(r'<a href="\1"\2 target="_blank" rel="noopener">', rendered)
        )

    def to_do(rendered: str) -> str:
        return _COMMAND.sub(_command, finish(rendered))

    return {
        "preconditions": to_do(render_markdown(preconditions or "")),
        "steps": [to_do(render_inline(s)) for s in steps],
        "expected": finish(render_markdown(expected or "")),
        "notes": finish(render_markdown(notes or "")),
    }
