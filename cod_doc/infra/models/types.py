"""Типы колонок, общие для моделей."""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING

from sqlalchemy import String
from sqlalchemy.types import TypeDecorator

if TYPE_CHECKING:
    from sqlalchemy.engine import Dialect


class UnknownStoredValueError(ValueError):
    """В колонке лежит значение, которого нет в доменном перечислении."""


class StrEnumType[E: StrEnum](TypeDecorator[E]):
    """``VARCHAR(length)`` в БД, член ``StrEnum`` в Python.

    DDL тот же, что у ``String(length)``: миграция при замене типа не нужна.

    Чтение неизвестного значения — ``UnknownStoredValueError``, а не строка:
    вернуть ``str`` под аннотацией ``E`` значило бы соврать всем читателям.
    Запись строку пропускает: через тот же bind идут параметры фильтров
    (``status == "pending"``), а присваивание литерала атрибуту ловит mypy.
    """

    impl = String
    cache_ok = True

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
        except ValueError as exc:
            msg = f"{value!r} — не значение {self.enum_cls.__name__}"
            raise UnknownStoredValueError(msg) from exc
