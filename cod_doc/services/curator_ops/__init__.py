"""ACU-009 (RFC 28 §3.6): закрытый реестр операций, которые исполняет одобренный doc_patch.

Approval ``doc_patch`` несёт операцию и её аргументы, а не текст, который
надо выполнить: исполняется только то, что перечислено здесь, и только
через сервисы, которые сами пишут ревизию и событие. Незнакомая операция —
ошибка, а не попытка угадать.

Контракт операции — :mod:`._base`; сами операции лежат в модулях по
сервису-владельцу, каждый экспортирует ``OPS``.
"""

from __future__ import annotations

from . import adr_ops, doc_ops, graph_ops, question_ops, story_ops, task_ops
from ._base import ApplyContext, Args, CuratorOp, CuratorOpError, HeadKind
from .doc_ops import retarget_links

__all__ = [
    "CURATOR_OPS",
    "ApplyContext",
    "Args",
    "CuratorOp",
    "CuratorOpError",
    "HeadKind",
    "require",
    "retarget_links",
]

CURATOR_OPS: dict[str, CuratorOp] = {}
for _module in (doc_ops, question_ops, adr_ops, graph_ops, story_ops, task_ops):
    if _taken := CURATOR_OPS.keys() & _module.OPS.keys():
        raise RuntimeError(f"{_module.__name__}: операции уже в реестре: {sorted(_taken)}")
    CURATOR_OPS.update(_module.OPS)


def require(op: str) -> CuratorOp:
    """Операция из реестра или :class:`CuratorOpError` — исполнять чужое нельзя."""
    try:
        return CURATOR_OPS[op]
    except KeyError:
        raise CuratorOpError(
            f"операция {op!r} не входит в реестр CURATOR_OPS: {sorted(CURATOR_OPS)}"
        ) from None
