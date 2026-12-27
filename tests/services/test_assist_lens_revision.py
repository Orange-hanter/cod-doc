"""ASI-074: линза ``revision`` — дифф, события интервала, задетые якоря (RFC 37 §14.2)."""

from __future__ import annotations

import json
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.config import Config
from cod_doc.domain.entities import (
    AssistMode,
    DocumentStatus,
    DocumentType,
    EntityKind,
    Priority,
    Sensitivity,
    TaskType,
)
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    AssistPolicyModel,
    AssistTurnModel,
    DocumentModel,
    LinkModel,
    ProjectModel,
    RevisionModel,
    SectionModel,
)
from cod_doc.services import (
    activity_service,
    approval_service,
    doc_service,
    llm_privacy,
    plan_service,
    revision_service,
    task_doc_service,
    task_service,
)
from cod_doc.services.assist_service import TargetRef, TurnResult, turn
from cod_doc.services.assist_service import lens_context as lc
from cod_doc.services.assist_service.errors import AssistPrivacyError, AssistTargetError
from cod_doc.services.assist_service.lenses import LENSES, resolve_target
from cod_doc.services.assist_service.lenses import TargetInfo as lenses_TargetInfo
from cod_doc.services.assist_service.policy import Caller
from tests._json import as_json
from tests._scripted_adapter import ScriptedAdapter, json_action

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.entities import Revision
    from cod_doc.domain.ids import ProjectId

AUTHOR = "human:alice"
BOB = "human:bob"
WRITER = Caller(AUTHOR, "writer", frozenset({"alice"}))
POLICY = llm_privacy.load_policy(None)
READY = {"action": "ready"}
ANSWER = {"action": "answer", "blocks": [{"text": "Ок.", "cites": []}]}


def _doc(s: Session, pid: ProjectId, key: str, anchor: str, body: str) -> int:
    doc = doc_service.create(
        s, project_id=pid, doc_key=key, title=f"Doc {key}", type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE, author=AUTHOR, path=f"docs/{key}.md", owner=AUTHOR,
        reindex=False,
    )  # fmt: skip
    assert doc.row_id is not None
    doc_service.add_section(
        s, project_id=pid, document_id=doc.row_id, anchor=anchor, heading=anchor.title(),
        level=2, position=0, body=body, author=AUTHOR, reindex=False,
    )  # fmt: skip
    return doc.row_id


def _patch(s: Session, pid: ProjectId, doc_id: int, body: str, author: str) -> None:
    doc_service.patch_section(
        s, project_id=pid, document_id=doc_id, anchor="setup", new_body=body, author=author,
        reason="уточнение", reindex=False,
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
        guide = _doc(s, p.row_id, "guide", "setup", "Шаг один.")
        _patch(s, p.row_id, guide, "Шаг один.\nШаг два.", BOB)
        _patch(s, p.row_id, guide, "Шаг один.\nШаг два.\nШаг три: проверка.", AUTHOR)
        _doc(s, p.row_id, "ref", "see", "Ставить по [[doc:guide]].")
        other = ProjectModel(slug="q", title="Q", root_path=str(tmp_path / "q"), config_json={})
        s.add(other)
        s.flush()
        _doc(s, other.row_id, "alien", "setup", "Чужой проект.")
        return p.row_id


@pytest.fixture
def s(factory: sessionmaker[Session], pid: ProjectId) -> Iterator[Session]:
    with transactional(factory) as session:
        yield session


def _section_revs(s: Session, doc_key: str = "guide") -> list[Revision]:
    row = s.scalars(
        select(SectionModel)
        .join(DocumentModel, DocumentModel.row_id == SectionModel.document_id)
        .where(DocumentModel.doc_key == doc_key, SectionModel.anchor == "setup")
    ).one()
    return revision_service.list_for_entity(
        s, EntityKind.SECTION, row.row_id, project_id=row.document.project_id
    )


def _link_id(s: Session) -> int:
    return s.scalars(select(LinkModel.row_id)).first() or 0


def _packet(
    s: Session, pid: ProjectId, rid: str, budget: int = 50_000
) -> dict[str, lc.ContextItem]:
    target = TargetRef("revision", rid)
    lens, info = resolve_target(s, pid, target)
    packet = lc.build(
        s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(budget)
    )
    return {str(i.ref): i for i in packet.items}


def test_resolve_revision(s: Session, pid: ProjectId) -> None:
    head = _section_revs(s)[-1]
    lens, info = resolve_target(s, pid, TargetRef.parse(f"revision:{head.revision_id}"))
    assert lens.name == "revision"
    assert (info.kind, info.ref, info.uid) == ("revision", head.revision_id, None)
    assert info.head_revision == head.revision_id
    assert "guide#setup" in info.title and AUTHOR in info.title
    alien = _section_revs(s, "alien")[-1]
    for ref in (alien.revision_id, "01NOPE", ""):
        with pytest.raises(AssistTargetError):
            resolve_target(s, pid, TargetRef("revision", ref))
    with pytest.raises(AssistTargetError, match="диапазон ревизий не поддерживается"):
        resolve_target(s, pid, TargetRef.parse(f"revision:{alien.revision_id}..{head.revision_id}"))


def test_context_packet_for_section_revision(s: Session, pid: ProjectId) -> None:
    revs = _section_revs(s)
    prev, head = revs[-2], revs[-1]
    assert prev.at is not None and head.at is not None
    inside = prev.at + (head.at - prev.at) / 2
    for kind, ts in (("note.inside", inside), ("note.after", head.at + timedelta(hours=1))):
        activity_service.emit(
            s, pid, kind, actor_kind="human", actor_id=BOB, scope_kind="section",
            scope_id="guide#setup", summary=kind, ts=ts,
        )  # fmt: skip
    s.flush()
    items = _packet(s, pid, head.revision_id)
    body = items[f"revision:{head.revision_id}"].body
    assert "+Шаг три: проверка." in body  # дифф
    assert AUTHOR in body and "уточнение" in body  # автор и причина
    assert "section:guide#setup" in body  # публичный ключ сущности
    assert f"{prev.revision_id} ({BOB}" in body  # предыдущая ревизия
    assert "задетые якоря: setup" in body
    events = items["activity:revision:" + head.revision_id].body
    assert "note.inside" in events and "note.after" not in events
    assert "section:ref#see" in items  # входящая ссылка на документ секции

    doc = doc_service.get(s, pid, "guide")
    assert doc is not None and doc.row_id is not None
    _patch(s, pid, doc.row_id, "Длинный шаг. " * 400, AUTHOR)
    long = _section_revs(s)[-1]
    body = _packet(s, pid, long.revision_id, budget=1000)[f"revision:{long.revision_id}"].body
    assert "обрезано" in body and len(body) < len(long.diff)


def test_section_revision_gated_by_document(s: Session, pid: ProjectId) -> None:
    """Дифф секции — текст документа: llm-ignore на документ или его файл закрывает ход."""
    target = TargetRef("revision", _section_revs(s)[-1].revision_id)
    lens, info = resolve_target(s, pid, target)
    for rule in ("doc:guide", "docs/guide.md"):
        closed = llm_privacy.load_policy(None, extra_ignore=[rule])
        with pytest.raises(AssistPrivacyError):
            lc.build(
                s, pid, lens, info, target, chips=(), policy=closed, budget=lc.ContextBudget(999)
            )


def _task(s: Session, pid: ProjectId) -> int:
    plan = plan_service.create_plan(s, project_id=pid, scope="pl", principle=None, author=AUTHOR)
    sec = plan_service.create_section(
        s, project_id=pid, plan_scope="pl", letter="A", title="A", author=AUTHOR
    )
    assert plan.row_id is not None and sec.row_id is not None
    task = task_service.create(
        s, project_id=pid, plan_id=plan.row_id, section_id=sec.row_id, task_id="TSK-009",
        title="Задача", type=TaskType.FEATURE, priority=Priority.MEDIUM, author=AUTHOR,
    )  # fmt: skip
    assert task.row_id is not None
    return task.row_id


@pytest.mark.parametrize(
    ("diff", "rule"),
    [
        ({"path": "docs/guide.md"}, "docs/guide.md"),
        ({"doc_key": "guide"}, "doc:guide"),
        ({"op": "move", "from": "docs/guide.md", "to": "docs/new.md"}, "docs/guide.md"),
        ({"note": "x" * 2000, "nested": [{"doc_key": "guide"}]}, "doc:guide"),
    ],
)
def test_non_document_revision_mentioning_ignored_doc_refused(
    s: Session, pid: ProjectId, diff: dict[str, Any], rule: str
) -> None:
    """Дифф задачи упоминает закрытый документ (ключом или путём, где угодно в JSON)."""
    rev = revision_service.write(
        s, project_id=pid, entity_kind=EntityKind.TASK, entity_id=_task(s, pid), author=AUTHOR,
        diff=json.dumps(diff, ensure_ascii=False),
    )  # fmt: skip
    target = TargetRef("revision", rev.revision_id)
    lens, info = resolve_target(s, pid, target)
    closed = llm_privacy.load_policy(None, extra_ignore=[rule])
    with pytest.raises(AssistPrivacyError):
        lc.build(s, pid, lens, info, target, chips=(), policy=closed, budget=lc.ContextBudget(999))
    lc.build(s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(999))


def test_unestablished_source_fails_closed(s: Session, pid: ProjectId) -> None:
    """Источник ревизии не установить (ссылки нет) — отказ; пустой предмет гейтится сам."""
    rev = revision_service.write(
        s, project_id=pid, entity_kind=EntityKind.LINK, entity_id=424242, author=AUTHOR,
        diff="{}",
    )  # fmt: skip
    target = TargetRef("revision", rev.revision_id)
    lens, info = resolve_target(s, pid, target)
    with pytest.raises(AssistPrivacyError):
        lc.build(s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(999))
    bare = lenses_TargetInfo("x", "y", None, "t", None, None)
    assert lc.gate_refs(bare) == ("x:y",)


def test_context_packet_for_task_revision(s: Session, pid: ProjectId) -> None:
    plan = plan_service.create_plan(s, project_id=pid, scope="pl", principle=None, author=AUTHOR)
    sec = plan_service.create_section(
        s, project_id=pid, plan_scope="pl", letter="A", title="A", author=AUTHOR
    )
    assert plan.row_id is not None and sec.row_id is not None
    task = task_service.create(
        s, project_id=pid, plan_id=plan.row_id, section_id=sec.row_id, task_id="TSK-001",
        title="Задача", type=TaskType.FEATURE, priority=Priority.MEDIUM, author=AUTHOR,
    )  # fmt: skip
    assert task.row_id is not None
    rid = revision_service.head_for_entity(s, EntityKind.TASK, task.row_id, project_id=pid)
    assert rid is not None
    items = _packet(s, pid, rid)
    assert "task:TSK-001" in items[f"revision:{rid}"].body
    assert not any(ref.startswith("section:") for ref in items)


@pytest.mark.parametrize("kind", ["link", "task_doc"])
def test_unknown_entity_kind_degrades(s: Session, pid: ProjectId, kind: str) -> None:
    if kind == "task_doc":
        plan = plan_service.create_plan(
            s, project_id=pid, scope="pl", principle=None, author=AUTHOR
        )
        sec = plan_service.create_section(
            s, project_id=pid, plan_scope="pl", letter="A", title="A", author=AUTHOR
        )
        assert plan.row_id is not None and sec.row_id is not None
        task = task_service.create(
            s, project_id=pid, plan_id=plan.row_id, section_id=sec.row_id, task_id="TSK-001",
            title="Задача", type=TaskType.FEATURE, priority=Priority.MEDIUM, author=AUTHOR,
        )  # fmt: skip
        assert task.row_id is not None
        task_doc_service.put(
            s, project_id=pid, task_row_id=task.row_id, key="design", title="Дизайн",
            body="Схема модулей.", author=AUTHOR,
        )  # fmt: skip
        s.flush()
        rid = s.scalars(
            select(RevisionModel.revision_id).where(RevisionModel.entity_kind == "task_doc")
        ).one()
    else:
        rid = revision_service.write(
            s, project_id=pid, entity_kind=EntityKind.LINK, entity_id=_link_id(s), author=AUTHOR,
            diff=json.dumps({"raw": "Схема модулей."}, ensure_ascii=False),
        ).revision_id  # fmt: skip
    body = _packet(s, pid, rid)[f"revision:{rid}"].body
    assert "Схема модулей." in body and AUTHOR in body


def test_legacy_unicode_escapes_are_readable(s: Session, pid: ProjectId) -> None:
    rev = revision_service.write(
        s, project_id=pid, entity_kind=EntityKind.LINK, entity_id=_link_id(s), author=AUTHOR,
        diff=json.dumps({"title": "Хранение"}),  # старые ревизии: ensure_ascii=True
    )  # fmt: skip
    assert "\\u0425" in rev.diff
    body = _packet(s, pid, rev.revision_id)[f"revision:{rev.revision_id}"].body
    assert "Хранение" in body and "\\u0425" not in body
    assert revision_service.diff_text(rev.diff) == '{"title": "Хранение"}'


def _cfg() -> Config:
    return Config(api_key="k", model="main-m", lite_model="lite-m")


async def test_generate_ops(factory: sessionmaker[Session], pid: ProjectId) -> None:
    assert LENSES["revision"].ops["generate"] == ("revision_annotate", "question_create")
    with transactional(factory, commit=False) as s:
        rid = _section_revs(s)[-1].revision_id
        other = _section_revs(s)[-2].revision_id

    def annotate(revision_id: str) -> dict[str, Any]:
        return {
            "action": "propose",
            "proposals": [
                {"op": "revision_annotate",
                 "args": {"revision_id": revision_id, "summary": "Добавлен шаг проверки.",
                          "questions": ["Нужен ли откат?"]},
                 "rationale": "Пояснение", "basis": ["E1"]}
            ],
            "answer": [{"text": "Пояснил.", "cites": []}],
        }  # fmt: skip

    adapter = ScriptedAdapter(
        [json_action(READY), json_action(annotate(other)), json_action(annotate(rid))]
    )
    res = await turn(
        factory, pid, adapter=adapter, caller=WRITER, cfg=_cfg(),
        target=TargetRef("revision", rid), mode=AssistMode.GENERATE, text="Вопросы автору",
    )  # fmt: skip
    assert isinstance(res, TurnResult)
    system = adapter.calls[1]["messages"][0]["content"]
    assert "\n- revision_annotate(" in system and "\n- question_create(" in system
    repair = adapter.calls[2]["messages"][-1]["content"]
    assert "предмет" in repair and rid in repair
    with transactional(factory, commit=False) as s:
        assert s.scalars(select(AssistTurnModel)).one().repairs == 1
        (approval,) = as_json(approval_service.list_approvals(s, pid))["items"]
        assert approval["payload"]["args"]["revision_id"] == rid


def test_revision_of_deleted_restricted_document_refused(s: Session, pid: ProjectId) -> None:
    """Документ был restricted и удалён: найти его нечем — дифф секции закрыт."""
    doc_id = _doc(s, pid, "secret", "setup", "Тайна.")
    doc_service.update_metadata(
        s, project_id=pid, document_id=doc_id, author=AUTHOR, sensitivity=Sensitivity.RESTRICTED,
        reindex=False,
    )  # fmt: skip
    _patch(s, pid, doc_id, "Тайна два.", AUTHOR)
    rid = _section_revs(s, "secret")[-1].revision_id
    doc_service.delete(s, project_id=pid, doc_key="secret", author=AUTHOR)
    s.flush()
    target = TargetRef("revision", rid)
    lens, info = resolve_target(s, pid, target)
    with pytest.raises(AssistPrivacyError):
        lc.build(s, pid, lens, info, target, chips=(), policy=POLICY, budget=lc.ContextBudget(999))
