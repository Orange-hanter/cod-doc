"""Контракт операции реестра CURATOR_OPS (ASI-032, RFC 37 §14.3 и §22.2).

Лист пакета: только stdlib и typing, чтобы модули операций и сам реестр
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
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

Args = dict[str, Any]
HeadKind = Literal["revision", "token", "none"]

_ID_CHARS = 8
_ARGS_AT = 2  # сигнатура половин: (session, project_id, args, …)


class CuratorOpError(ValueError):
    """Предложение нельзя исполнить: незнакомая операция или нет её предмета."""


def check_keys(args: Args, *, required: tuple[str, ...], optional: tuple[str, ...] = ()) -> None:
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

    def check(self, args: Args) -> None:
        check_keys(args, required=tuple(self.required), optional=tuple(self.optional))


def _guarded[**P, R](fn: Callable[P, R], params: Params | None) -> Callable[P, R]:
    """Сначала allowlist ``params``, если задан; оставшийся ``KeyError`` — ``CuratorOpError``."""

    @wraps(fn)
    def wrapper(*a: P.args, **kw: P.kwargs) -> R:
        if params is not None:
            params.check(a[_ARGS_AT] if len(a) > _ARGS_AT else kw["args"])  # type: ignore[arg-type]
        try:
            return fn(*a, **kw)
        except KeyError as exc:
            raise CuratorOpError(f"нет обязательного аргумента {exc.args[0]!r}") from None

    return wrapper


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


@dataclass(frozen=True, slots=True)
class CuratorOp:
    head: Callable[[Session, ProjectId, Args], str | None]
    apply: Callable[[Session, ProjectId, Args, str, ApplyContext], dict[str, Any]]
    preview: Callable[[Session, ProjectId, Args], str]
    head_kind: HeadKind
    params: Params
    #: Ключи args, задающие предмет правки; их нельзя менять при правке предложения (ASI-038).
    subject_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in ("head", "apply", "preview"):
            checked = self.params if name != "head" else None
            object.__setattr__(self, name, _guarded(getattr(self, name), checked))
