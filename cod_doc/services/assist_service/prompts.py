"""Системный промпт ассистента (RFC 37 §11.3, §13.4): файлы ``skills/assist/``.

Порядок частей фиксирован, стабильная часть впереди — провайдер кэширует префикс.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Final

from cod_doc.core.skills import SKILLS_ROOT, _parse_frontmatter
from cod_doc.domain.entities import AssistMode

ASSIST_SKILL_DIR: Final = SKILLS_ROOT / "assist"
SCHEMA_START: Final = "<!-- assist-action-schema -->"
SCHEMA_END: Final = "<!-- /assist-action-schema -->"
# Блок схемы в SKILL.md — справка для людей: модели схему своего шага даёт цикл хода, а
# полный набор действий подсказывал шагу чтения answer/propose, которых у него нет.
_SCHEMA_BLOCK: Final = re.compile(
    rf"\n*{re.escape(SCHEMA_START)}.*?{re.escape(SCHEMA_END)}\n*", re.DOTALL
)


def _resolve(relative: str) -> Path:
    p = PurePosixPath(relative)
    if p.is_absolute() or ".." in p.parts:
        raise ValueError(f"prompt path must be relative inside skills/assist: {relative!r}")
    return ASSIST_SKILL_DIR / p


@lru_cache(maxsize=64)
def _load(path: Path, mtime_ns: int) -> str:
    return _parse_frontmatter(path.read_text(encoding="utf-8"))[1]


def load(relative: str) -> str:
    """Тело файла ``skills/assist/<relative>`` без frontmatter."""
    path = _resolve(relative)
    return _load(path, path.stat().st_mtime_ns)  # FileNotFoundError несёт путь


def system_prompt(*, mode: AssistMode | str, lens_prompt: str) -> str:
    skill = _SCHEMA_BLOCK.sub("\n\n", load("SKILL.md"))
    return "\n\n".join((skill, load(f"modes/{AssistMode(mode).value}.md"), load(lens_prompt)))


def lens_prompt_exists(relative: str) -> bool:
    return _resolve(relative).is_file()
