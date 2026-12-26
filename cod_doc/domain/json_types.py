"""JSON как тип: вместо ``dict[str, Any]`` там, где форма правда не известна.

Известна форма — нужен ``TypedDict`` (мы строим ответ) или модель pydantic (мы
читаем чужой ввод). ``JsonObject`` остаётся для прозрачной передачи: JSON-колонка
общего вида, тело, которое слой только хранит или пересылает.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date

type JsonScalar = bool | int | float | str | None
type JsonValue = JsonScalar | list[JsonValue] | dict[str, JsonValue]
type JsonObject = dict[str, JsonValue]
#: Вход «только прочитать»: ковариантен по значениям, в отличие от ``JsonObject``.
type JsonMapping = Mapping[str, JsonValue]

type YamlScalar = bool | int | float | str | date | None
#: Что отдаёт ``yaml.safe_load`` и держит frontmatter: JSON плюс даты.
type YamlValue = YamlScalar | list[YamlValue] | dict[str, YamlValue]


def without_enums(value: object) -> object:
    """То же значение, где члены ``StrEnum`` заменены строками.

    В JSON они уедут одинаково, но ``str()`` и ``repr()`` списка или словаря печатают
    ``<TaskStatus.TODO: 'todo'>``. Нужна там, где контейнер кладут в текст или меряют его длину.
    """
    if isinstance(value, str):
        return str(value)
    if isinstance(value, Mapping):
        return {without_enums(key): without_enums(item) for key, item in value.items()}
    if isinstance(value, list):
        return [without_enums(item) for item in value]
    return value
