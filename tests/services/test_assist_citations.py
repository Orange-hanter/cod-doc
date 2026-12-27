"""ASI-019: реестр evidence сессии и проверка цитат (RFC 37 §10, §13.4)."""

from __future__ import annotations

from cod_doc.services.assist_service.citations import (
    STRICT_CITE_OPS,
    Block,
    EvidenceRegistry,
    extract_cites,
    render_blocks,
    validate_blocks,
    validate_ids,
)
from tests._json import as_json

REV = "a1b2c3d4e5f6a7b8"


def test_register_assigns_sequential_ids_with_revision() -> None:
    reg = EvidenceRegistry()
    e1 = reg.register("section", "section:KEY#a", REV, 100)
    e2 = reg.register("adr", "adr:ADR-001", "r2", 50)
    assert (e1.id, e1.ref, e1.revision) == ("E1", "section:KEY#a", REV)
    assert (e2.id, e2.ref, e2.revision) == ("E2", "adr:ADR-001", "r2")
    assert reg.register("section", "section:KEY#a", REV, 100) == e1
    e3 = reg.register("section", "section:KEY#a", "newer", 100)
    assert e3.id == "E3"
    assert reg.known("E1") and reg.get("E1") == e1  # старая ревизия остаётся цитируемой


def test_registry_survives_between_turns() -> None:
    first = EvidenceRegistry()
    first.register("section", "section:K#a", REV, 10)
    first.register("adr", "adr:ADR-1", None, 20)
    payload = [
        {"id": e.id, "kind": e.kind, "ref": e.ref, "revision": e.revision, "tokens": e.tokens}
        for e in first.new_since(0)
    ]
    restored = EvidenceRegistry.from_payloads(as_json([payload[:1], payload[1:]]))
    assert restored.known("E2")
    assert restored.register("task", "task:T-1", "r", 5).id == "E3"
    assert restored.register("adr", "adr:ADR-1", None, 20).id == "E2"  # дедупликация сохранилась


def test_new_since_returns_only_fresh() -> None:
    reg = EvidenceRegistry()
    reg.register("a", "a:1", "r", 1)
    mark = reg.mark()
    assert reg.new_since(mark) == []
    e = reg.register("a", "a:2", "r", 1)
    assert reg.new_since(mark) == [e]


def test_validate_blocks_marks_unconfirmed() -> None:
    reg = EvidenceRegistry()
    reg.register("section", "section:K#a", REV, 10)
    got = validate_blocks(
        reg,
        [
            {"text": "a", "cites": ["E1", "E9"]},
            {"text": "b", "cites": ["E9"]},
            {"text": "c"},
        ],
    )
    assert got == (
        Block("a", ("E1",), True),
        Block("b", (), False),
        Block("c", (), False),
    )
    assert validate_ids(reg, ["E9", "E1", "E1"]) == ("E1",)


def test_inline_markers_are_extracted() -> None:
    reg = EvidenceRegistry()
    for i in range(3):
        reg.register("a", f"a:{i}", "r", 1)
    text = "так решено [E2], см. также [E2][E3]"
    assert extract_cites(text) == ("E2", "E3")
    (block,) = validate_blocks(reg, [{"text": text, "cites": ["E1"]}])
    assert block.cites == ("E1", "E2", "E3")
    assert block.text == text
    assert block.confirmed is True
    rendered = render_blocks((block, Block("второй", (), False)))
    assert rendered == f"{text} [E1]\n\nвторой [не подтверждено]"


def test_refused_read_is_not_citable() -> None:
    reg = EvidenceRegistry()
    assert reg.register("section", "section:K#a", REV, 10, refused=True) is None
    assert not reg.known("E1")
    assert reg.index_text() == ""
    assert reg.register("section", "section:K#b", REV, 10).id == "E1"


def test_index_for_prompt_lists_id_ref_revision_size() -> None:
    reg = EvidenceRegistry()
    reg.register("section", "section:KEY#anchor", "0123456789abcdef", 420)
    reg.register("adr", "adr:ADR-1", None, 7)
    assert reg.index_text().splitlines() == [
        "E1 section:KEY#anchor rev=01234567 ~420t",
        "E2 adr:ADR-1 rev=- ~7t",
    ]


def test_strict_cite_ops() -> None:
    assert frozenset({"adr_create", "adr_update", "question_answer"}) == frozenset(STRICT_CITE_OPS)
