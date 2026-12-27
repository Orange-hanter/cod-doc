"""ASI-065: линза ``section`` — предмет, пакет контекста, пробелы, выделение (RFC 37 §14)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.config import Config
from cod_doc.domain.entities import AssistMode, DocumentStatus, DocumentType, EntityKind
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import AssistPolicyModel, ProjectModel, SectionModel
from cod_doc.services import doc_service, llm_privacy, revision_service
from cod_doc.services.assist_service import TargetRef, TurnResult, gaps, turn
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service.errors import AssistTargetError
from cod_doc.services.assist_service.lenses import LENSES, lens_for, resolve_target
from cod_doc.services.assist_service.policy import Caller
from tests._scripted_adapter import ScriptedAdapter, json_action

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
POLICY = llm_privacy.load_policy(None, extra_ignore=["doc:secret"])
SETUP = TargetRef("section", "guide#setup")
LONG = "Как поставить сервис: шаги, переменные окружения, проверка. " * 8  # > порога
WRITER = Caller(AUTHOR, "writer", frozenset({"alice"}))


def _doc(s: Session, pid: ProjectId, key: str, *sections: tuple[str, str]) -> None:
    doc = doc_service.create(
        s, project_id=pid, doc_key=key, title=f"Doc {key}", type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE, author=AUTHOR, path=f"{key}.md", owner=AUTHOR,
        reindex=False, preamble=f"Преамбула {key}.",
    )  # fmt: skip
    assert doc.row_id is not None
    for pos, (anchor, body) in enumerate(sections):
        doc_service.add_section(
            s, project_id=pid, document_id=doc.row_id, anchor=anchor, heading=anchor.title(),
            level=2, position=pos, body=body, author=AUTHOR,
        )  # fmt: skip


@pytest.fixture
def factory(engine_with_schema: Any) -> sessionmaker[Session]:
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Any) -> int:
    with transactional(factory) as s:
        p = ProjectModel(slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        s.add(AssistPolicyModel(project_id=p.row_id, access_level="draft", changed_by="x"))
        _doc(s, p.row_id, "other", ("main", "Другой документ: содержимое цели ссылки."))
        _doc(
            s, p.row_id, "guide",
            ("intro", "Вводная часть руководства."),
            ("setup", LONG + "\nСм. [[doc:other]]."),
            ("usage", "Как пользоваться после установки."),
        )  # fmt: skip
        _doc(s, p.row_id, "ref", ("see", "Ставить по [[doc:guide]]."))
        _doc(s, p.row_id, "secret", ("hidden", "Тайная заметка про [[doc:guide]]."))
        return p.row_id


@pytest.fixture
def s(factory: sessionmaker[Session], pid: ProjectId) -> Iterator[Session]:
    with transactional(factory) as session:
        yield session


def _set_body(s: Session, pid: ProjectId, anchor: str, body: str) -> None:
    doc = doc_service.get(s, pid, "guide")
    assert doc is not None and doc.row_id is not None
    doc_service.patch_section(
        s, project_id=pid, document_id=doc.row_id, anchor=anchor, new_body=body, author=AUTHOR,
        reindex=False,
    )  # fmt: skip


def test_resolve_section_target(s: Session, pid: ProjectId) -> None:
    assert lens_for(SETUP).name == "section"
    lens, info = resolve_target(s, pid, SETUP)
    row = s.scalars(select(SectionModel).where(SectionModel.anchor == "setup")).one()
    head = revision_service.head_for_entity(s, EntityKind.SECTION, row.row_id, project_id=pid)
    assert lens.name == "section"
    assert (info.kind, info.ref, info.uid) == ("section", "guide#setup", row.uid)
    assert (info.head_revision, info.graph_ref) == (head, "section:guide#setup")
    assert head is not None
    # форма CLI: `section:guide#setup` разбирается в ref='guide', anchor='setup'
    assert resolve_target(s, pid, TargetRef.parse("section:guide#setup"))[1] == info
    for ref in ("guide#nope", "nope#setup", "guide"):
        with pytest.raises(AssistTargetError):
            resolve_target(s, pid, TargetRef("section", ref))


def _packet(s: Session, pid: ProjectId, budget: int = 50_000) -> lc.PacketResult:
    lens, info = resolve_target(s, pid, SETUP)
    return lc.build(
        s, pid, lens, info, SETUP, chips=(), policy=POLICY, budget=lc.ContextBudget(budget)
    )


def test_context_packet(s: Session, pid: ProjectId) -> None:
    packet = _packet(s, pid)
    items = {i.ref: i for i in packet.items}
    assert items["section:guide#setup"].source == "target"
    assert "Как поставить сервис" in items["section:guide#setup"].body
    assert "Преамбула guide." in items["document:guide"].body
    assert "Вводная часть" in items["section:guide#intro"].body  # предыдущая
    assert "Как пользоваться" in items["section:guide#usage"].body  # следующая
    assert "содержимое цели ссылки" in items["document:other"].body  # исходящая ссылка
    assert "section:ref#see" in items  # входящая ссылка на документ
    assert not any("secret" in str(i.ref) or "Тайная" in i.body for i in packet.items)
    assert ("section:secret#hidden", "llm-ignore") in packet.refused

    for budget in (200, 300, 1000):
        small = _packet(s, pid, budget)
        assert sum(i.tokens for i in small.items) <= budget
        assert small.items[0].ref == "section:guide#setup"
    assert _packet(s, pid, 200).truncated


def test_gaps_short_section_and_no_links(s: Session, pid: ProjectId) -> None:
    from cod_doc.services.assist_service.gaps import SECTION_MIN_CHARS

    assert gaps(s, pid, SETUP).gaps == ()
    _set_body(s, pid, "setup", "x" * (SECTION_MIN_CHARS - 20) + " [[doc:other]]")
    assert [g.rule for g in gaps(s, pid, SETUP).gaps] == ["section.too_short"]
    _set_body(s, pid, "setup", LONG)
    assert [g.rule for g in gaps(s, pid, SETUP).gaps] == ["section.no_outgoing_links"]
    _set_body(s, pid, "setup", LONG + " [[doc:missing]]")
    card = gaps(s, pid, SETUP)
    assert [g.rule for g in card.gaps] == ["section.broken_links"]
    assert (card.lens, card.target.ref) == ("section", "guide#setup")


def _cfg() -> Config:
    return Config(api_key="k", model="main-m", lite_model="lite-m")


async def _turn(
    factory: sessionmaker[Session], pid: ProjectId, adapter: ScriptedAdapter, **kw: Any
) -> TurnResult:
    kw.setdefault("text", "Объясни")
    kw.setdefault("mode", AssistMode.DISCUSS)
    res = await turn(factory, pid, adapter=adapter, caller=WRITER, cfg=_cfg(), **kw)
    assert isinstance(res, TurnResult)
    return res


ANSWER = {"action": "answer", "blocks": [{"text": "Ок.", "cites": []}]}


async def test_selection_reaches_prompt(factory: sessionmaker[Session], pid: ProjectId) -> None:
    adapter = ScriptedAdapter([json_action({"action": "ready"}), json_action(ANSWER)])
    target = TargetRef("section", "guide#setup", selection="абзац про шаги", anchor="setup")
    await _turn(factory, pid, adapter, target=target)
    last = adapter.calls[-1]["messages"][-1]
    assert last["role"] == "user"
    assert last["content"].startswith("Объясни\n\n")
    assert "Выделено (#setup): абзац про шаги" in last["content"]

    long = TargetRef("section", "guide#setup", selection="я" * 2500, anchor="setup")
    adapter = ScriptedAdapter([json_action({"action": "ready"}), json_action(ANSWER)])
    await _turn(factory, pid, adapter, target=long)
    content = adapter.calls[-1]["messages"][-1]["content"]
    assert "я" * 1999 + "…" in content
    assert "я" * 2000 not in content


async def test_generate_ops_are_section_patch_and_question_create(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    assert LENSES["section"].ops["generate"] == ("section_patch", "question_create")
    adapter = ScriptedAdapter([json_action({"action": "ready"}), json_action(ANSWER)])
    await _turn(factory, pid, adapter, target=SETUP, mode=AssistMode.GENERATE, text="Сократи")
    system = adapter.calls[-1]["messages"][0]["content"]
    assert "\n- section_patch(" in system and "\n- question_create(" in system
    assert "\n- section_add(" not in system
