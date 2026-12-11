"""Ошибки справочника ролей — лист без зависимостей (по образцу ``doc_errors``)."""

from __future__ import annotations


class PersonaError(ValueError):
    """Запись роли отвергнута: неверный ключ, вид, имя или запрещённая операция."""


class PersonaNameTakenError(PersonaError):
    """Название или алиас уже занят другой ролью; ``holder`` — её ключ."""

    def __init__(self, name: str, holder: str, holder_title: str) -> None:
        super().__init__(f"имя {name!r} уже занято ролью {holder} («{holder_title}»)")
        self.name = name
        self.holder = holder


class PersonaNotFoundError(LookupError):
    pass
