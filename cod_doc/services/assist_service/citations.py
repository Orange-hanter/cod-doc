"""Реестр evidence сессии и проверка цитат (RFC 37 §10, §13.4).

Каждое чтение получает ``E<n>`` с ревизией источника на момент чтения; блок ответа без
валидной цитаты помечается ``confirmed=False``. Модуль — лист (только stdlib) и не знает
о БД: реестр строится из payload-ов реплик ``evidence`` (читает вызывающий), новые записи
вызывающий пишет репликой после шага.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Literal, NotRequired, TypedDict, overload

from pydantic import TypeAdapter

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from cod_doc.domain.json_types import JsonMapping, JsonObject, JsonValue

__all__ = [
    "CITE_RE",
    "CLOSED_SOURCE",
    "MAX_DROPPED_CHARS",
    "STRICT_CITE_OPS",
    "UNCONFIRMED_MARK",
    "Block",
    "Evidence",
    "EvidenceRegistry",
    "StrictBody",
    "StrictCiteError",
    "StrictSpec",
    "assemble_strict",
    "extract_cites",
    "render_blocks",
    "validate_blocks",
    "validate_ids",
]

CITE_RE: Final = re.compile(r"\[E(\d+)\]")
_MARKER: Final = re.compile(r"\s*\[E\d+\]")
UNCONFIRMED_MARK: Final = "[не подтверждено]"
CLOSED_SOURCE: Final = "[источник закрыт]"
#: Потолок текста отброшенного блока в payload; полный текст остаётся в реплике модели.
MAX_DROPPED_CHARS: Final = 500


@dataclass(frozen=True, slots=True)
class StrictSpec:
    fields: tuple[str, ...]  # текстовые поля операции, которые собирает сервер
    required: tuple[str, ...]  # пустое после фильтра поле делает предложение невалидным


_ADR_FIELDS: Final = ("context", "decision", "alternatives", "consequences")
#: Операции, текст которых собирается только из подтверждённых блоков (RFC 37 §10, §22.2).
STRICT_CITE_OPS: Final[Mapping[str, StrictSpec]] = MappingProxyType(
    {
        "adr_create": StrictSpec(_ADR_FIELDS, ("decision",)),
        "adr_update": StrictSpec(_ADR_FIELDS, ()),
        "question_answer": StrictSpec(("resolution",), ()),
    }
)
_REV_SHOWN: Final = 8


@dataclass(frozen=True, slots=True)
class Evidence:
    id: str  # 'E7'
    kind: str
    ref: str
    revision: str | None
    tokens: int


@dataclass(frozen=True, slots=True)
class Block:
    text: str
    cites: tuple[str, ...]
    confirmed: bool


class _EvidenceRow(TypedDict):
    id: str
    kind: str
    ref: str
    revision: NotRequired[str | None]
    tokens: NotRequired[int | None]


_EVIDENCE_ROWS: Final = TypeAdapter(list[_EvidenceRow])


class EvidenceRegistry:
    """Нумерация сквозная по сессии: цитата из прошлого хода остаётся валидной."""

    def __init__(self, known: Iterable[Evidence] = ()) -> None:
        self._items: list[Evidence] = []
        self._by_id: dict[str, Evidence] = {}
        self._by_key: dict[tuple[str, str | None], Evidence] = {}
        self._next = 1
        for e in known:
            self._add(e)
            self._next = max(self._next, int(e.id[1:]) + 1)

    @classmethod
    def from_payloads(cls, payloads: Iterable[list[JsonValue]]) -> EvidenceRegistry:
        """Payload реплик ``kind='evidence'``: ``[{id, kind, ref, revision, tokens}]``."""
        return cls(
            Evidence(
                id=p["id"],
                kind=p["kind"],
                ref=p["ref"],
                revision=p.get("revision"),
                tokens=p.get("tokens") or 0,
            )
            for payload in payloads
            for p in _EVIDENCE_ROWS.validate_python(payload)
        )

    def _add(self, e: Evidence) -> None:
        self._items.append(e)
        self._by_id[e.id] = e
        self._by_key[(e.ref, e.revision)] = e

    @overload
    def register(
        self, kind: str, ref: str, revision: str | None, tokens: int, *, refused: Literal[True]
    ) -> None: ...
    @overload
    def register(
        self,
        kind: str,
        ref: str,
        revision: str | None,
        tokens: int,
        *,
        refused: Literal[False] = False,
    ) -> Evidence: ...
    def register(
        self, kind: str, ref: str, revision: str | None, tokens: int, *, refused: bool = False
    ) -> Evidence | None:
        """Тот же ``(ref, revision)`` — прежний идентификатор; отказанное чтение не цитируется."""
        if refused:
            return None
        found = self._by_key.get((ref, revision))
        if found is not None:
            return found
        e = Evidence(f"E{self._next}", kind, ref, revision, tokens)
        self._next += 1
        self._add(e)
        return e

    def mark(self) -> int:
        return len(self._items)

    def new_since(self, mark: int) -> list[Evidence]:
        return self._items[mark:]

    def known(self, evidence_id: str) -> bool:
        return evidence_id in self._by_id

    def get(self, evidence_id: str) -> Evidence | None:
        return self._by_id.get(evidence_id)

    def index_text(self, closed: Callable[[str], bool] = lambda _ref: False) -> str:
        """По строке на evidence: ``E3 section:KEY#anchor rev=0123abcd ~420t``.

        Источник, ставший закрытым (``closed``), — без имени: ``E3 [источник закрыт]``.
        """
        return "\n".join(
            f"{e.id} {CLOSED_SOURCE}"
            if closed(e.ref)
            else f"{e.id} {e.ref} rev={(e.revision or '-')[:_REV_SHOWN]} ~{e.tokens}t"
            for e in self._items
        )


def _dedupe(ids: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(ids))


def extract_cites(text: str) -> tuple[str, ...]:
    return _dedupe(f"E{n}" for n in CITE_RE.findall(text))


def validate_ids(registry: EvidenceRegistry, ids: Sequence[str]) -> tuple[str, ...]:
    """Для ``basis`` и ``remarks.cites``: неизвестные идентификаторы удаляются."""
    return tuple(i for i in _dedupe(map(str, ids)) if registry.known(i))


def validate_blocks(
    registry: EvidenceRegistry, raw: Sequence[Mapping[str, object]]
) -> tuple[Block, ...]:
    blocks = []
    for item in raw:
        text = str(item.get("text") or "")
        given = item.get("cites")
        given = given if isinstance(given, list | tuple) else ()
        cites = validate_ids(registry, [*map(str, given), *extract_cites(text)])
        blocks.append(Block(text, cites, confirmed=bool(cites)))
    return tuple(blocks)


def render_blocks(blocks: Sequence[Block]) -> str:
    """Текст реплики: блок без цитаты несёт метку, подтверждённый — недостающие маркеры цитат."""
    parts = []
    for b in blocks:
        missing = "".join(f"[{c}]" for c in b.cites if f"[{c}]" not in b.text)
        tail = missing if b.confirmed else UNCONFIRMED_MARK
        parts.append(f"{b.text} {tail}" if tail else b.text)
    return "\n\n".join(parts)


@dataclass(frozen=True, slots=True)
class StrictBody:
    args: JsonObject  # исходные args + собранные поля
    dropped: tuple[str, ...]  # тексты отброшенных блоков, в порядке появления
    cites: tuple[str, ...]  # цитаты вошедших блоков — в основание предложения


class StrictCiteError(ValueError):
    """Строгое тело собрать нельзя; текст — для починки моделью."""

    def __init__(self, message: str, dropped: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.dropped = dropped


def assemble_strict(
    op: str, args: JsonMapping, body_blocks: Mapping[str, Sequence[Block]] | None
) -> StrictBody:
    """Собрать строгие поля ``op`` из подтверждённых блоков; у прочих операций args как есть."""
    spec = STRICT_CITE_OPS.get(op)
    if spec is None:
        return StrictBody(dict(args), (), ())
    blocks = body_blocks or {}
    if direct := [f for f in spec.fields if f in args]:
        raise StrictCiteError(
            f"поле {direct[0]!r} передаётся только блоками body_blocks с цитатами, не в args"
        )
    if unknown := [f for f in blocks if f not in spec.fields]:
        raise StrictCiteError(
            f"в body_blocks нет поля {unknown[0]!r}; допустимы: {', '.join(spec.fields)}"
        )
    out = dict(args)
    dropped: list[str] = []
    cites: list[str] = []
    for name in spec.fields:
        kept = []
        for b in blocks.get(name, ()):
            text = _MARKER.sub("", b.text).strip()
            if not text:  # пустой блок или одни маркеры: нечего ни писать, ни показывать
                continue
            if b.confirmed:
                kept.append(text)
                cites += b.cites
            else:
                dropped.append(b.text.strip()[:MAX_DROPPED_CHARS])
        if kept:
            out[name] = "\n\n".join(kept)
    if empty := [f for f in spec.required if f not in out]:
        lost = f"; блоки без цитаты отброшены: {' | '.join(dropped)}" if dropped else ""
        raise StrictCiteError(
            f"обязательное поле {empty[0]!r} пусто: нужен блок body_blocks с цитатой{lost}",
            tuple(dropped),
        )
    return StrictBody(out, tuple(dropped), _dedupe(cites))
