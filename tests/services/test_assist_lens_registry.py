"""ASI-016: гейт реестра линз (RFC 37 §14.1)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from cod_doc.domain.entities import AssistTargetKind
from cod_doc.services.assist_service import prompts
from cod_doc.services.assist_service.gaps import RULE_IDS
from cod_doc.services.assist_service.lenses import LENSES, READ_TOOL_NAMES, _no_remarks
from cod_doc.services.curator_ops import CURATOR_OPS

if TYPE_CHECKING:
    from cod_doc.services.assist_service.policy import _LensLike

#: Операции линз, которых ещё нет в CURATOR_OPS (появляются в секции C).
#: Список только уменьшается и обязан стать пустым после ASI-035…ASI-037.
PENDING_OPS: Final[dict[str, str]] = {}
PENDING_MAX: Final = 0


def test_registry_invariants() -> None:
    kinds = {k.value for k in AssistTargetKind}
    for name, lens in LENSES.items():
        assert lens.name == name
        assert lens.ops["discuss"] == ()
        assert lens.ops["check"] == ()
        assert prompts.lens_prompt_exists(lens.prompt)
        assert lens.target_kind in kinds
        assert lens.target_kind.value == name  # ключ реестра — значение перечисления домена
        assert set(lens.read_tools) <= set(READ_TOOL_NAMES)
        for op in lens.ops["generate"]:
            assert op in CURATOR_OPS or op in PENDING_OPS, f"{name}: {op}"
        for a in lens.actions:  # быстрое действие видно по своей операции (ASI-056)
            assert a.op is None or a.op in lens.ops[a.mode.value], f"{name}: {a.name}"
        like: _LensLike = lens  # структурная совместимость с policy
        assert like.turn_access in {"writer", "question"}


def test_document_lens_expand_action() -> None:
    """ASI-062: «Развернуть документ» — generate с операцией section_add."""
    by_name = {a.name: a for a in LENSES["document"].actions}
    assert by_name["expand"].mode.value == "generate"
    assert by_name["expand"].op == "section_add"
    # ASI-063: «Применить комментарии» — generate с операцией section_patch
    assert by_name["apply_comments"].mode.value == "generate"
    assert by_name["apply_comments"].op == "section_patch"


#: Линзы с детерминированными правилами режима check (ASI-078, ASI-079).
CHECKED: Final = frozenset({"document", "question", "plan", "revision", "adr", "section"})


def test_checks_registered() -> None:
    for name, lens in LENSES.items():
        if name in CHECKED:
            assert lens.checks is not _no_remarks, name
        else:
            assert lens.checks is _no_remarks, name
    assert _no_remarks(None, 0, None) == []  # type: ignore[arg-type]


def test_pending_ops_only_shrink() -> None:
    assert len(PENDING_OPS) <= PENDING_MAX
    stale = [op for op in PENDING_OPS if op in CURATOR_OPS]
    assert not stale, f"уже в CURATOR_OPS, уберите из PENDING_OPS: {stale}"


def test_gap_rule_ids_are_unique_and_prefixed() -> None:
    assert set(RULE_IDS) == set(LENSES)
    seen: set[str] = set()
    for lens, ids in RULE_IDS.items():
        for rid in ids:
            assert rid.startswith(f"{lens}."), rid
            assert rid not in seen
            seen.add(rid)
