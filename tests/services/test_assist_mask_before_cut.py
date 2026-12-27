"""DEBT-101: пакет ассистента маскирует текст до обрезки, а не после.

Текст набит секретами подряд: где бы ни прошла обрезка, она попадает внутрь одного из них,
и начало секрета (``ghp_``) остаётся, если маска сработала позже.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from sqlalchemy import update

from cod_doc.domain.entities import EntityKind, Priority
from cod_doc.infra.models import DocumentModel, ProjectModel
from cod_doc.services import (
    adr_service,
    comment_service,
    doc_service,
    llm_privacy,
    relation_service,
    revision_service,
    search_service,
    story_service,
)
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service import read_tools as rt
from cod_doc.services.assist_service.lenses import SELECTION_MAX_CHARS, TargetRef, resolve_target
from tests._roles import role

from .test_assist_lens_context import AUTHOR, _doc, seeded  # noqa: F401 — фикстура

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

#: Длиннее своей замены: иначе маска растягивает текст, и начало секрета срезает предел пакета.
_KEY = "ghp_" + "Q" * 36
_WALL = f"{_KEY} " * 400
_POLICY = llm_privacy.load_policy(None, extra_mask=[r"ВНУТР-\d{8}"])


def _packet(
    s: Session, pid: ProjectId, raw: str, *, budget: int = 20_000, utterance: str | None = None
) -> lc.PacketResult:
    target = TargetRef.parse(raw)
    lens, info = resolve_target(s, pid, target)
    return lc.build(
        s, pid, lens, info, target, chips=(), policy=_POLICY,
        budget=lc.ContextBudget(budget), utterance=utterance,
    )  # fmt: skip


def _leaky_doc(s: Session, pid: ProjectId) -> int:
    _doc(s, pid, "d/leak")
    doc = doc_service.get(s, pid, "d/leak")
    assert doc is not None and doc.row_id is not None
    s.execute(
        update(DocumentModel).where(DocumentModel.row_id == doc.row_id).values(preamble=_WALL)
    )
    for i, anchor in enumerate(("a", "b", "c"), 1):
        doc_service.add_section(
            s, project_id=pid, document_id=doc.row_id, anchor=anchor, heading=anchor, level=2,
            position=i, body=_WALL, author=AUTHOR,
        )  # fmt: skip
    comment_service.create(s, project_id=pid, document_id=doc.row_id, body=_WALL, author=AUTHOR)
    s.expire_all()
    return doc.row_id


def _sent(packet: lc.PacketResult) -> str:
    """Текст пакета, каким его получит модель: шлюз маскирует его ещё раз."""
    return llm_privacy.mask(_POLICY, lc.render(packet)).text


def _clean(packet: lc.PacketResult) -> None:
    text = _sent(packet)
    assert "[masked:github_pat]" in text
    assert "ghp_" not in text
    assert packet.masked > 0


@pytest.mark.parametrize("raw", ["document:d/leak", "section:d/leak#b"])
def test_document_text_is_masked_before_the_cut(seeded, raw: str) -> None:  # noqa: F811
    s, pid = seeded
    _leaky_doc(s, pid)

    _clean(_packet(s, pid, raw))


def test_adr_and_story_are_masked_before_the_cut(seeded) -> None:  # noqa: F811
    s, pid = seeded
    adr_service.create(
        s, project_id=pid, title="Ключи", adr_id="ADR-009", author=AUTHOR, decision=_WALL
    )
    story_service.create(
        s, project_id=pid, story_id="US-009", acted_by=role(s, pid, "dev"), narrative=_WALL,
        priority=Priority.MEDIUM, author=AUTHOR,
    )  # fmt: skip

    relation_service.relate(
        s, project_id=pid, from_ref="question:Q-001", type="about",
        to_ref="story:US-009", author=AUTHOR,
    )  # fmt: skip

    _clean(_packet(s, pid, "adr:ADR-009"))
    _clean(_packet(s, pid, "question:Q-001"))
    # заголовок истории — начало её текста, он режется отдельно
    _clean(_packet(s, pid, "story:US-009"))


def test_revision_diff_is_masked_before_the_cut(seeded) -> None:  # noqa: F811
    s, pid = seeded
    doc_id = _leaky_doc(s, pid)
    doc_service.patch_section(
        s, project_id=pid, document_id=doc_id, anchor="a", new_body=_WALL + "конец",
        author=AUTHOR, reason="правка", reindex=False,
    )  # fmt: skip
    section = next(
        x for x in doc_service.get_sections(s, doc_id, project_id=pid) if x.anchor == "a"
    )
    assert section.row_id is not None
    head = revision_service.head_for_entity(s, EntityKind.SECTION, section.row_id, project_id=pid)

    for budget in (1500, 1504, 1508):  # предел сдвигается, секрет под ним меняется
        _clean(_packet(s, pid, f"revision:{head}", budget=budget))
    # 33 тыс. символов диффа под маской — около 16 тыс.: в предел 20 тыс. он входит целиком
    assert "дифф:" in lc.render(_packet(s, pid, f"revision:{head}", budget=10_000))


def test_master_excerpt_is_masked_before_the_cut(seeded, tmp_path: Path) -> None:  # noqa: F811
    s, pid = seeded
    (tmp_path / "MASTER.md").write_text(_WALL, encoding="utf-8")
    s.get_one(ProjectModel, pid).root_path = str(tmp_path)
    s.flush()

    _clean(_packet(s, pid, "project"))


def test_search_snippet_does_not_carry_a_torn_secret(seeded) -> None:  # noqa: F811
    """FTS режет по словам: ``token = …`` остаётся слева, а значение приходит без него."""
    s, pid = seeded
    pad = "слово " * 40
    adr_service.create(
        s, project_id=pid, title="Доступ", adr_id="ADR-009", author=AUTHOR,
        decision=f"{pad} token = hunter2.alpha.beta.gamma.delta.epsilon.zeta.eta.theta.iota "
        f"провайдер {pad}",
    )  # fmt: skip
    search_service.reindex_all(s, pid)
    raw = search_service.search(s, project_id=pid, query="iota", scope="adr")
    assert "iota" in str(raw["by_kind"]["adr"]), "без маски выдержка несёт часть секрета"

    packet = _packet(s, pid, "project", utterance="iota")
    ctx = rt.ReadContext(session=s, project_id=pid, policy=_POLICY, read_tokens=2000)
    found = rt.READ_TOOLS["ctx_search"].run(ctx, {"query": "iota"})

    for text in (lc.render(packet), found.text):
        assert "adr:ADR-009" in text
        assert "theta" not in text


def test_search_snippet_of_a_title_does_not_carry_a_torn_secret(seeded) -> None:  # noqa: F811
    """Секрет только в заголовке: тело чистое, но выдержка вырезана из заголовка."""
    s, pid = seeded
    adr_service.create(
        s, project_id=pid, adr_id="ADR-009", author=AUTHOR, decision="без секретов",
        title="слово " * 20
        + "token = hunter2.alpha.beta.gamma.delta.epsilon.zeta.eta.theta.iota провайдер "
        + "слово " * 20,
    )  # fmt: skip
    search_service.reindex_all(s, pid)
    query = {"project_id": pid, "query": "iota", "scope": "adr"}
    (raw,) = search_service.search(s, **query)["by_kind"]["adr"]
    assert "theta" in raw["snippet"] and "token" not in raw["snippet"]

    (hit,) = search_service.search(s, **query, clean=llm_privacy.masker(_POLICY))["by_kind"]["adr"]

    assert "theta" not in hit["snippet"] + hit["title"]


def test_search_title_of_a_story_is_masked_before_the_cut(seeded) -> None:  # noqa: F811
    s, pid = seeded
    story_service.create(
        s, project_id=pid, story_id="US-009", acted_by=role(s, pid, "dev"),
        narrative=f"склад {_WALL}", priority=Priority.MEDIUM, author=AUTHOR,
    )  # fmt: skip
    search_service.reindex_all(s, pid)

    packet = _packet(s, pid, "project", utterance="склад")

    assert "story:US-009" in lc.render(packet)
    _clean(packet)


def test_search_snippet_without_secrets_is_untouched(seeded) -> None:  # noqa: F811
    s, pid = seeded
    search_service.reindex_all(s, pid)
    args = {"project_id": pid, "query": "решение", "scope": "adr"}

    plain = search_service.search(s, **args)

    assert plain["total"] > 0
    assert search_service.search(s, **args, clean=llm_privacy.masker(_POLICY)) == plain


@pytest.mark.parametrize("secret", [_KEY, "ВНУТР-12345678"])
def test_selection_does_not_keep_the_beginning_of_a_secret(secret: str) -> None:
    """Своей маски ``TargetRef`` не знает: разрезанное слово отбрасывается целиком."""
    head = ("аб " * SELECTION_MAX_CHARS)[: SELECTION_MAX_CHARS - 9] + " "

    selection = TargetRef("question", "Q-1", selection=f"{head}{secret} хвост").selection

    assert selection is not None
    assert secret[:5] not in selection
    assert len(selection) <= SELECTION_MAX_CHARS


def test_selection_that_fits_after_the_mask_has_no_ellipsis() -> None:
    text = f"{_KEY} " * (SELECTION_MAX_CHARS // len(_KEY) + 1) + "конец"
    assert len(text) > SELECTION_MAX_CHARS

    selection = TargetRef("question", "Q-1", selection=text).selection

    assert selection is not None
    assert selection.endswith("конец")
