"""Контракт операции реестра CURATOR_OPS (ASI-032, RFC 37 §14.3 и §22.2).

Лист пакета: только stdlib, typing и pydantic, чтобы модули операций и сам реестр
импортировали его без колец.

У операции три половины:

- ``head`` — токен устаревания предмета правки. Предложение помнит его на
  момент составления (``base_revision_id``); разошёлся — предмет поменяли
  после предложения, и правка могла устареть. Что это за токен, говорит
  ``head_kind``: ``revision`` — ``revision_id`` головы сущности; ``token`` —
  строка состояния у сущности без ревизий; ``none`` — ``head`` всегда ``None``.
- ``preview`` — проверка аргументов и предмета **без записи**; возвращает
  непустой diff, с которым создаётся approval.
- ``apply`` — сама правка от имени того, кто одобрил.

``params`` — allowlist аргументов с описанием каждого: его проверяет обёртка
``preview`` и ``apply`` (``head`` читает только предмет), его же ассистент показывает
модели (ASI-043).
"""

from __future__ import annotations

import difflib
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

from pydantic import TypeAdapter, ValidationError

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from enum import StrEnum

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

HeadKind = Literal["revision", "token", "none"]

_ID_CHARS = 8


class CuratorOpError(ValueError):
    """Предложение нельзя исполнить: незнакомая операция или нет её предмета."""


def check_keys(
    args: Mapping[str, object], *, required: tuple[str, ...], optional: tuple[str, ...] = ()
) -> None:
    """Все ``required`` на месте, посторонних ключей нет (allowlist полей)."""
    if missing := [k for k in required if k not in args]:
        raise CuratorOpError(f"нет обязательных аргументов: {missing}")
    if extra := sorted(set(args) - {*required, *optional}):
        raise CuratorOpError(f"аргументы вне допустимого набора: {extra}")


@dataclass(frozen=True, slots=True)
class Params:
    """Аргументы операции: имя → короткое описание; порядок — порядок в подсказке модели."""

    required: Mapping[str, str]
    optional: Mapping[str, str]

    def check(self, args: Mapping[str, object]) -> None:
        check_keys(args, required=tuple(self.required), optional=tuple(self.optional))


def enum_arg[E: StrEnum](kind: type[E], raw: object) -> E:
    """Значение аргумента как член ``kind``; не строка — та же ``ValueError``, что у enum."""
    if not isinstance(raw, str):
        raise ValueError(f"{raw!r} is not a valid {kind.__name__}")
    return kind(raw)


@contextmanager
def _missing_argument() -> Iterator[None]:
    """Оставшийся ``KeyError`` — ``CuratorOpError``."""
    try:
        yield
    except KeyError as exc:
        raise CuratorOpError(f"нет обязательного аргумента {exc.args[0]!r}") from None


def _parse[T](kind: type[T], args: Mapping[str, object]) -> T:
    """Сырые аргументы → ``TypedDict`` операции: только JSON-значения, чужие ключи отброшены."""
    try:
        return TypeAdapter(kind).validate_python(dict(args))
    except ValidationError as exc:
        error = exc.errors()[0]
        name = ".".join(str(part) for part in error["loc"][:1])
        if error["type"] == "missing":
            raise CuratorOpError(f"нет обязательного аргумента {name!r}") from None
        raise CuratorOpError(f"аргумент {name!r} — не JSON-значение") from None


def field_diff(label: str, old: str | None, new: str | None) -> str:
    """Unified diff одного текстового поля; пустая строка — поле не изменилось."""
    old_lines, new_lines = (old or "").splitlines(), (new or "").splitlines()
    return "\n".join(
        difflib.unified_diff(old_lines, new_lines, f"{label}", f"{label}", lineterm="")
    )


@dataclass(frozen=True, slots=True)
class ApplyContext:
    """Провенанс исполняемой правки; уходит в ``revision.reason`` сервиса-владельца."""

    approval_id: str | None = None  # None — вызов вне approval (тесты)
    proposed_by: str | None = None  # approval.requested_by

    def reason(self, op: str, detail: str = "") -> str:
        """``doc_patch 3f2a9c1e: section_patch docs/x.md#setup (предложил agent:assist)``."""
        head = f"doc_patch {self.approval_id[:_ID_CHARS]}" if self.approval_id else "doc_patch"
        text = f"{head}: {op} {detail}".rstrip()
        return f"{text} (предложил {self.proposed_by})" if self.proposed_by else text


class CuratorOp(Protocol):
    """Операция реестра глазами исполнителя: аргументы ещё не разобраны."""

    @property
    def head_kind(self) -> HeadKind: ...

    @property
    def params(self) -> Params: ...

    @property
    def subject_keys(self) -> tuple[str, ...]:
        """Ключи args, задающие предмет правки; их нельзя менять при правке (ASI-038)."""
        ...

    def head(
        self, session: Session, project_id: ProjectId, args: Mapping[str, object]
    ) -> str | None: ...

    def preview(
        self, session: Session, project_id: ProjectId, args: Mapping[str, object]
    ) -> str: ...

    def apply(
        self,
        session: Session,
        project_id: ProjectId,
        args: Mapping[str, object],
        author: str,
        ctx: ApplyContext,
    ) -> Mapping[str, object]: ...


@dataclass(frozen=True, slots=True)
class Op[HeadT, ArgsT]:
    """Операция с типом аргументов: ``preview`` и ``apply`` видят один ``ArgsT``.

    ``head`` читает только предмет правки (``HeadT``): в сохранённом предложении
    остальные аргументы для него необязательны.
    """

    head_args: type[HeadT]
    args: type[ArgsT]
    head_fn: Callable[[Session, ProjectId, HeadT], str | None]
    preview_fn: Callable[[Session, ProjectId, ArgsT], str]
    apply_fn: Callable[[Session, ProjectId, ArgsT, str, ApplyContext], Mapping[str, object]]
    head_kind: HeadKind
    params: Params
    subject_keys: tuple[str, ...] = ()

    def head(
        self, session: Session, project_id: ProjectId, args: Mapping[str, object]
    ) -> str | None:
        with _missing_argument():
            return self.head_fn(session, project_id, _parse(self.head_args, args))

    def preview(self, session: Session, project_id: ProjectId, args: Mapping[str, object]) -> str:
        self.params.check(args)
        with _missing_argument():
            return self.preview_fn(session, project_id, _parse(self.args, args))

    def apply(
        self,
        session: Session,
        project_id: ProjectId,
        args: Mapping[str, object],
        author: str,
        ctx: ApplyContext,
    ) -> Mapping[str, object]:
        self.params.check(args)
        with _missing_argument():
            return self.apply_fn(session, project_id, _parse(self.args, args), author, ctx)
