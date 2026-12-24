"""Право на решение, которое принимает только человек: приёмка истории, сценарий, прогон.

Это правило авторизации, а не вывод роли: ``actor_kind_for_author`` классифицирует
журнал и всё незнакомое (``cli``, ``mcp``) относит к человеку или системе — для права
это дыра. Автора называет сам вызывающий, поэтому MCP таких действий не выставляет.
"""

from __future__ import annotations


class HumanDecisionError(ValueError):
    """Решение человека записывает не ``human:<имя>``."""


def is_named_human(author: str) -> bool:
    """Только явный ``human:<имя>``; остальным — отказ."""
    prefix, _, ident = author.partition(":")
    return prefix == "human" and bool(ident.strip())


def require_human(author: str, action: str) -> None:
    if not is_named_human(author):
        raise HumanDecisionError(
            f"{action} может только явно названный человек, автор `human:<имя>` "
            f"(в CLI — --author human:<имя>), а не {author!r}"
        )
