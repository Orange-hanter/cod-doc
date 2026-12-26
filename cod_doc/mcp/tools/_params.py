"""Параметр тула со словарём, который проверяет сам тул или сервис.

Обычный случай — аннотация доменным ``StrEnum``: значение отсеет FastMCP. ``one_of``
нужен там, где тул принимает алиас или отвечает своей подсказкой: ``enum`` виден в
схеме, а чужое значение доходит до тула.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from pydantic import BeforeValidator, Field

if TYPE_CHECKING:
    from collections.abc import Iterable

    from pydantic.fields import FieldInfo


#: ``Annotated[Priority | None, EMPTY_IS_NONE]`` — агенты заполняют необязательные поля
#: пустой строкой: в фильтре она значит «без фильтра», в правке — «не менять».
EMPTY_IS_NONE: Final = BeforeValidator(lambda value: None if value == "" else value)


def one_of(values: Iterable[str]) -> FieldInfo:
    """``Annotated[str, one_of(Priority)]`` → ``{"type": "string", "enum": [...]}``."""
    field: FieldInfo = Field(json_schema_extra={"enum": [str(value) for value in values]})
    return field
