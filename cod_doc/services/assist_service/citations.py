"""Реестр evidence сессии и проверка цитат (RFC 37 §10, §13.4).

Каждое чтение получает ``E<n>`` с ревизией источника на момент чтения; блок ответа без
валидной цитаты помечается ``confirmed=False``. Модуль — лист (только stdlib) и не знает
о БД: реестр строится из payload-ов реплик ``evidence`` (читает вызывающий), новые записи
вызывающий пишет репликой после шага.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal, overload

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

__all__ = [
    "CITE_RE",
    "STRICT_CITE_OPS",
    "Block",
    "Evidence",
    "EvidenceRegistry",
    "blocks_to_markdown",
    "extract_cites",
    "validate_blocks",
    "validate_ids",
]

CITE_RE: Final = re.compile(r"\[E(\d+)\]")
#: Операции, тело которых собирается только из подтверждённых блоков (применяет ASI-041).
STRICT_CITE_OPS: Final = frozenset({"adr_create", "adr_update", "question_answer"})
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
    def from_payloads(cls, payloads: Iterable[Sequence[Mapping[str, Any]]]) -> EvidenceRegistry:
        """Payload реплик ``kind='evidence'``: ``[{id, kind, ref, revision, tokens}]``."""
        return cls(
            Evidence(
                id=str(p["id"]),
                kind=str(p["kind"]),
                ref=str(p["ref"]),
                revision=p.get("revision"),
                tokens=int(p.get("tokens") or 0),
            )
            for payload in payloads
            for p in payload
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

    def index_text(self) -> str:
        """По строке на evidence: ``E3 section:KEY#anchor rev=0123abcd ~420t``."""
        return "\n".join(
            f"{e.id} {e.ref} rev={(e.revision or '-')[:_REV_SHOWN]} ~{e.tokens}t"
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
    registry: EvidenceRegistry, raw: Sequence[Mapping[str, Any]]
) -> tuple[Block, ...]:
    blocks = []
    for item in raw:
        text = str(item.get("text") or "")
        cites = validate_ids(registry, [*(item.get("cites") or ()), *extract_cites(text)])
        blocks.append(Block(text, cites, confirmed=bool(cites)))
    return tuple(blocks)


def blocks_to_markdown(blocks: Sequence[Block]) -> str:
    return "\n\n".join(b.text for b in blocks)
