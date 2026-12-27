"""Чтение ответа так, как его видит клиент: разобранный JSON без типа.

Сервис объявляет JSON-поле ``JsonValue``, а карточку — объединением ``TypedDict``:
для кода это защита, а тест знает, какую ветку он вызвал, и проверяет её ключи
в рантайме. ``KeyError`` в тесте — такое же падение, как ошибка типов.
"""

from __future__ import annotations

from typing import Any


def as_json(payload: object) -> Any:
    return payload
