"""Параметр тула со словарём, который проверяет сам тул или сервис.

Обычный случай — аннотация доменным ``StrEnum``: значение отсеет FastMCP. ``one_of``
нужен там, где тул принимает алиас или отвечает своей подсказкой: ``enum`` виден в
схеме, а чужое значение доходит до тула.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import Field

if TYPE_CHECKING:
    from collections.abc import Iterable

    from pydantic.fields import FieldInfo


def one_of(values: Iterable[str]) -> FieldInfo:
    """``Annotated[str, one_of(Priority)]`` → ``{"type": "string", "enum": [...]}``."""
    field: FieldInfo = Field(json_schema_extra={"enum": [str(value) for value in values]})
    return field
