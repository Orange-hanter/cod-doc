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
