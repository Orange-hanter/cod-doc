"""Типы колонок, общие для моделей."""

from __future__ import annotations

import logging
from enum import StrEnum
from typing import TYPE_CHECKING, cast

from sqlalchemy import String
from sqlalchemy.types import TypeDecorator

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect
    from sqlalchemy.types import TypeEngine


logger = logging.getLogger("cod_doc.infra")


class StrEnumType[E: StrEnum](TypeDecorator[E]):
    """``VARCHAR(length)`` в БД, член ``StrEnum`` в Python.

    DDL тот же, что у ``String(length)``: миграция при замене типа не нужна.

    Неизвестное значение (правка мимо сервисов, реплика новее этой версии) читается
    как есть, строкой, с предупреждением в лог. Исключение здесь запирало бы проект
    целиком: строку читают и захват изменений на ``commit``, и ``pull``, — одна
    испорченная запись отменяла бы чужие. Упадёт тот, кому нужен именно член enum.
    Запись строку пропускает: через тот же bind идут параметры фильтров
    (``status == "pending"``), а присваивание литерала атрибуту ловит mypy.
    """

    impl: TypeEngine[str] | type[TypeEngine[str]] = String
    cache_ok: bool | None = True

    def __init__(self, enum_cls: type[E], length: int) -> None:
        super().__init__(length)
        # Оба атрибута — под именами параметров: из них SQLAlchemy строит ключ кэша.
        self.enum_cls = enum_cls
        self.length = length

    def process_bind_param(self, value: E | str | None, dialect: Dialect) -> str | None:
        return None if value is None else str(value)

    def process_result_value(self, value: str | None, dialect: Dialect) -> E | None:
        if value is None:
            return None
        try:
            return self.enum_cls(value)
        except ValueError:
            logger.warning("%r — не значение %s", value, self.enum_cls.__name__)
            return cast("E", value)
