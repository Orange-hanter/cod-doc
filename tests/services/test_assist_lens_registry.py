"""ASI-016: гейт реестра линз (RFC 37 §14.1)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

from cod_doc.domain.entities import AssistTargetKind
from cod_doc.services.assist_service import prompts
from cod_doc.services.assist_service.gaps import RULE_IDS
from cod_doc.services.assist_service.lenses import LENSES, READ_TOOL_NAMES
from cod_doc.services.curator_ops import CURATOR_OPS

if TYPE_CHECKING:
    from cod_doc.services.assist_service.policy import _LensLike

#: Операции линз, которых ещё нет в CURATOR_OPS (появляются в секции C).
#: Список только уменьшается и обязан стать пустым после ASI-035…ASI-037.
PENDING_OPS: Final[dict[str, str]] = {
    "question_create": "ASI-032",
    "question_update": "ASI-032",
    "question_option_add": "ASI-032",
    "question_option_update": "ASI-032",
    "question_answer": "ASI-033",
    "adr_create": "ASI-033",
    "relate": "ASI-034",
    "section_patch": "ASI-032",
    "section_add": "ASI-032",
}
PENDING_MAX: Final = 9


def test_registry_invariants() -> None:
    kinds = {k.value for k in AssistTargetKind}
    for name, lens in LENSES.items():
        assert lens.name == name
        assert lens.ops["discuss"] == ()
        assert lens.ops["check"] == ()
        assert prompts.lens_prompt_exists(lens.prompt)
        assert lens.target_kind in kinds
        assert set(lens.read_tools) <= set(READ_TOOL_NAMES)
        for op in lens.ops["generate"]:
            assert op in CURATOR_OPS or op in PENDING_OPS, f"{name}: {op}"
        like: _LensLike = lens  # структурная совместимость с policy
        assert like.turn_access in {"writer", "question"}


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
