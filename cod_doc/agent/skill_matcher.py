"""PCA-002: select skills relevant to a task by keyword-matching against
the SKILL.md frontmatter ``description``.

Минимальный triggered-loader: для каждой задачи берём её title /
description / type, нормализуем регистр + кириллицу, проверяем подстрочно
keywords из ``description`` соответствующего скилла. Возвращаем список
SKILL.md-путей в порядке, в котором их грузит ``Orchestrator`` перед
LLM-вызовом.

Интеграция:
- ``Orchestrator._compose_system_prompt(task)`` собирает строку из
  ``orchestrator/SKILL.md`` + match'нутых триггер-скиллов.
- Match'ер чистый — нет I/O в hot path; все skill-records кешируются на
  первый вызов.
"""

from __future__ import annotations

import re
from functools import lru_cache
from typing import TYPE_CHECKING

from cod_doc.core.skills import SKILLS_ROOT, iter_skill_records

if TYPE_CHECKING:
    from pathlib import Path

    from cod_doc.core.project import Task


# Skip the orchestrator base — it's always preloaded by `prompts.py`.
_BASE_SKILL = "orchestrator"

_TRIGGERS_LABEL = re.compile(r"(?:триггеры|triggers):", re.IGNORECASE)
_MIN_PROSE_LEN = 3
_MIN_TRIGGER_LEN = 2

# Pure-prose connectives that would over-match.
_CONNECTIVES = frozenset(
    {"and", "the", "for", "from", "with", "когда", "это", "для", "при", "или", "что", "etc"}
)


def _normalize(text: str) -> str:
    """Lowercase + strip punctuation for keyword matching.

    Handles both Latin and Cyrillic; we don't transliterate — just remove
    punctuation that would split otherwise-matching tokens.
    """
    text = text.lower()
    text = re.sub(r"[^\wЀ-ӿ]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _extract_keywords(description: str) -> list[str]:
    """Pull keyword tokens out of a SKILL.md ``description`` block.

    Strategy: split on commas / semicolons / newlines and pass each token
    through :func:`_normalize` — the same form the task text is compared in,
    otherwise ``trade-off`` could never match (DEBT-078). Prose before the
    "Триггеры:" / "Triggers:" label goes through the same split, but only the
    explicit list may hold two-letter triggers such as ``OQ``.
    """
    prose, *listed = _TRIGGERS_LABEL.split(description, maxsplit=1)
    out: list[str] = []
    for text, min_len in ((prose, _MIN_PROSE_LEN), ("".join(listed), _MIN_TRIGGER_LEN)):
        tokens = (_normalize(tok) for tok in re.split(r"[,;\n]+", text))
        out += [tok for tok in tokens if len(tok) >= min_len and tok not in _CONNECTIVES]
    return out


def _matches(keyword: str, haystack: str) -> bool:
    """Substring match; a two-letter trigger must be a whole word."""
    if len(keyword) < _MIN_PROSE_LEN:
        return f" {keyword} " in f" {haystack} "
    return keyword in haystack


@lru_cache(maxsize=1)
def _skill_index() -> list[tuple[str, Path, list[str]]]:
    """Cached: ``[(name, SKILL.md path, [keywords])]`` for triggered skills.

    Built once per process. Cleared by tests via
    :func:`_skill_index.cache_clear` if they mutate the on-disk catalog.
    The orchestrator base is excluded — it's preloaded unconditionally.
    """
    out: list[tuple[str, Path, list[str]]] = []
    for record in iter_skill_records():
        name = record["name"]
        if name == _BASE_SKILL:
            continue
        skill_md = SKILLS_ROOT / name / "SKILL.md"
        kw = _extract_keywords(record.get("description", ""))
        out.append((name, skill_md, kw))
    return out


def select_skills(task: Task) -> list[Path]:
    """Return the list of triggered SKILL.md paths for ``task``.

    Matches on lowercase substrings of ``task.title`` + ``task.description``
    + ``task.kind``. Order of returned paths matches catalog order
    (alphabetical by name). Returns an empty list when no skill triggers —
    caller still gets the orchestrator base from ``prompts.SYSTEM_PROMPT``.
    """
    haystack = _normalize(
        " ".join(
            x
            for x in (
                getattr(task, "title", "") or "",
                getattr(task, "description", "") or "",
                getattr(task, "kind", "") or "",
            )
            if x
        )
    )
    if not haystack:
        return []

    matched: list[Path] = []
    for _name, path, keywords in _skill_index():
        for kw in keywords:
            if _matches(kw, haystack):
                matched.append(path)
                break
    return matched


def compose_system_prompt(base: str, triggered_paths: list[Path]) -> str:
    """Return ``base`` + concatenation of triggered SKILL.md bodies.

    Each triggered body is appended after a separator block so the LLM
    sees the structure clearly. SKILL.md frontmatter is stripped (between
    ``---`` fences) — it's metadata for the matcher, not the LLM.
    """
    parts: list[str] = [base.rstrip()]
    for path in triggered_paths:
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        if text.startswith("---\n"):
            end = text.find("\n---\n", 4)
            if end != -1:
                text = text[end + 5 :].lstrip()
        parts.append("\n\n---\n\n" + text.rstrip())
    return "".join(parts)
