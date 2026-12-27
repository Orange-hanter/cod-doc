"""ASI-040: действие propose создаёт ждущий решения doc_patch (RFC 37 §10, §13.4, §14.3, §22)."""

from __future__ import annotations

import contextlib
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.config import Config
from cod_doc.domain.entities import (
    AssistAccessLevel,
    AssistMode,
    DocumentStatus,
    DocumentType,
    Sensitivity,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    ActivityEventModel,
    AssistMessageModel,
    AssistPolicyModel,
    AssistSessionModel,
    AssistTurnModel,
    ProjectModel,
    RevisionModel,
)
from cod_doc.services import (
    approval_service,
    doc_service,
    llm_privacy,
    question_service,
    request_identity,
)
from cod_doc.services.assist_service import (
    TargetRef,
    TurnResult,
    proposals,
    turn,
    turn_run,
    turn_start,
)
from cod_doc.services.assist_service.lenses import TargetInfo, resolve_target
from cod_doc.services.assist_service.policy import Caller
from cod_doc.services.curator_ops import CURATOR_OPS
from cod_doc.services.request_identity import Identity
from tests._json import as_json
from tests._scripted_adapter import ScriptedAdapter, json_action

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy.orm import Session, sessionmaker

    from cod_doc.domain.ids import ProjectId

UID = "proj-uid-prop"
DOC = TargetRef("document", "d/one")
Q1 = TargetRef("question", "Q-001")
WRITER = Caller("human:alice", "writer", frozenset({"alice"}))
BODY = "Старое тело.\n"
PATCH = {"doc_key": "d/one", "anchor": "cfg", "new_body": "Новое тело.\n"}
READY = {"action": "ready"}
ANSWER = {"action": "answer", "blocks": [{"text": "Готово [E1].", "cites": []}]}


def _propose(*items: tuple[str, dict[str, Any]]) -> dict[str, Any]:
    return {
        "action": "propose",
        "proposals": [
            {"op": op, "args": args, "rationale": f"Зачем {op}", "basis": ["E1", "E99"]}
            for op, args in items
        ],
        "answer": [{"text": "Предлагаю правку [E1].", "cites": ["E1"]}],
    }


def _cfg() -> Config:
    return Config(api_key="k", model="main-m", lite_model="lite-m")


def _script(*steps: dict[str, Any]) -> ScriptedAdapter:
    return ScriptedAdapter([json_action(s) for s in steps])


@pytest.fixture
def factory(engine_with_schema: Any) -> sessionmaker[Session]:
    return make_session_factory(engine_with_schema)


@pytest.fixture
def pid(factory: sessionmaker[Session], tmp_path: Any) -> int:
    with transactional(factory) as s:
        p = ProjectModel(uid=UID, slug="p", title="P", root_path=str(tmp_path), config_json={})
        s.add(p)
        s.flush()
        s.add(AssistPolicyModel(project_id=p.row_id, access_level="draft", changed_by="x"))
        question_service.create(
            s, project_id=p.row_id, title="Q", question="?", author="human:alice",
            question_id="Q-001", owner="alice",
        )  # fmt: skip
        doc = doc_service.create(
            s, project_id=p.row_id, doc_key="d/one", title="One", type=DocumentType.MODULE_SPEC,
            status=DocumentStatus.ACTIVE, author="human:alice", path="d/one.md",
            owner="human:alice", reindex=False,
        )  # fmt: skip
        assert doc.row_id is not None
        doc_service.add_section(
            s, project_id=p.row_id, document_id=doc.row_id, anchor="cfg", heading="Cfg", level=2,
            position=0, body=BODY, author="human:alice",
        )  # fmt: skip
        return p.row_id


@contextlib.contextmanager
def _token(role: str) -> Iterator[None]:
    identity = Identity(
        actor_uid="uid-a", handle="alice", kind="human", token_label="t",
        authors={"alice": "human"}, roles={UID: role},
    )  # fmt: skip
    with request_identity.bind(identity):
        request_identity.enter_project(UID, "p")
        yield


async def _turn(
    factory: sessionmaker[Session], pid: ProjectId, adapter: ScriptedAdapter, **kw: Any
) -> TurnResult:
    kw.setdefault("text", "Поправь секцию")
    kw.setdefault("mode", AssistMode.GENERATE)
    kw.setdefault("caller", WRITER)
    kw.setdefault("target", DOC)
    res = await turn(factory, pid, adapter=adapter, cfg=_cfg(), **kw)
    assert isinstance(res, TurnResult)
    return res


def _approvals(s: Session, pid: ProjectId) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = as_json(approval_service.list_approvals(s, pid)["items"])
    return items


def _body(s: Session, pid: ProjectId) -> str:
    doc = doc_service.get(s, pid, "d/one")
    assert doc is not None and doc.row_id is not None
    (section,) = doc_service.get_sections(s, doc.row_id, project_id=pid)
    return section.body


def _thread(s: Session) -> list[AssistMessageModel]:
    return list(s.scalars(select(AssistMessageModel).order_by(AssistMessageModel.seq)))


def _direct(
    s: Session,
    pid: ProjectId,
    *drafts: tuple[str, dict[str, Any]],
    target: TargetRef = DOC,
    **kw: Any,
) -> list[proposals.ProposalOutcome]:
    """``proposals.propose`` без цикла: ход поставлен ``turn_start``, предложения даны готовыми."""
    row = s.scalars(select(AssistSessionModel)).first()
    if row is None:
        turn_start(
            s, pid, text="Поправь", mode=AssistMode.GENERATE, caller=WRITER, target=target,
            cfg=_cfg(),
        )  # fmt: skip
        row = s.scalars(select(AssistSessionModel)).one()
    turn_row = s.scalars(select(AssistTurnModel)).first()
    assert turn_row is not None
    _, info = resolve_target(s, pid, target)
    kw.setdefault("allowed_ops", ("question_create", "section_patch", "section_add"))
    return proposals.propose(
        s, pid, row=row, turn=turn_row, target=info, cfg=_cfg().assist,
        policy=llm_privacy.load_policy(None),
        drafts=[proposals.ProposalDraft(op, args, "Зачем", ("E1",)) for op, args in drafts],
        **kw,
    )  # fmt: skip


async def test_generate_turn_creates_pending_doc_patch(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    adapter = _script(READY, _propose(("section_patch", PATCH)))
    with _token("writer"):  # событие approval.requested пишет сервер от agent:assist
        res = await _turn(factory, pid, adapter)

    assert res.stopped == "answered"
    assert '"action":"propose"' in adapter.calls[1]["messages"][0]["content"]
    system = adapter.calls[1]["messages"][0]["content"]
    assert "\n- question_create(" in system and "\n- section_add(" in system
    assert "\n- section_patch(doc_key, anchor, new_body, [comment_ids]) — " in system
    with transactional(factory, commit=False) as s:
        (approval,) = _approvals(s, pid)
        payload = approval["payload"]
        assert res.proposals == (approval["approval_id"],)
        assert (approval["status"], approval["requested_by"]) == ("pending", "agent:assist")
        assert payload["extra"] == {
            "session_id": res.session_id,
            "turn_no": 1,
            "basis": ["E1"],  # неизвестный E99 удалён
            "dropped_blocks": [],
            "proposed_by": "human:alice",
        }
        assert "+Новое тело." in payload["diff"]
        assert payload["base_revision_id"] == CURATOR_OPS["section_patch"].head(s, pid, PATCH)
        assert payload["base_revision_id"] is not None
        assert _body(s, pid) == BODY
        (event,) = s.scalars(
            select(ActivityEventModel).where(ActivityEventModel.kind == "assist.turn")
        )
        assert as_json(event.payload)["returned"]["proposals"] == [approval["approval_id"]]
    kinds = [m.kind.value for m in res.messages]
    assert kinds.count("proposal") == 1 and kinds[-1] == "text"
    card = next(m for m in res.messages if m.kind.value == "proposal")
    assert card.payload == {
        "approval_id": approval["approval_id"],
        "op": "section_patch",
        "basis": ["E1"],
        "dropped_blocks": [],
        "outcome": "created",
        "sources": ["document:d/one"],  # ASI-089: на чём построено обоснование
    }
    assert (card.author, card.body) == ("agent:assist", "Зачем section_patch")


async def test_level_lowered_after_turn_start_creates_no_proposal(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    with transactional(factory) as s:
        ticket = turn_start(
            s, pid, text="Поправь", mode=AssistMode.GENERATE, caller=WRITER, target=DOC, cfg=_cfg()
        )
    with transactional(factory) as s:  # фоновый ход ещё не исполнен, а проект уже read
        policy = s.get(AssistPolicyModel, pid)
        assert policy is not None
        policy.access_level = AssistAccessLevel.READ
    adapter = _script(READY, _propose(("section_patch", PATCH)))
    res = await turn_run(factory, pid, ticket.turn_id, adapter=adapter, cfg=_cfg())

    assert (res.stopped, res.proposals, adapter.remaining) == ("answered", (), 0)
    kinds = [m.kind.value for m in res.messages]
    assert kinds.count("proposal") == 0 and kinds[-1] == "text"
    (error,) = [m for m in res.messages if m.kind.value == "error"]
    assert error.payload == {"code": "access_level", "level": "read", "retryable": False}
    with transactional(factory, commit=False) as s:
        assert _approvals(s, pid) == []


async def test_applied_proposal_is_authored_by_resolver(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    res = await _turn(factory, pid, _script(READY, _propose(("section_patch", PATCH))))
    (approval_id,) = res.proposals

    with transactional(factory) as s:
        out = approval_service.resolve(
            s, pid, approval_id, decision="approve", resolved_by="human:dakh"
        )
        revision = s.scalars(
            select(RevisionModel).where(RevisionModel.revision_id == out["revision_id"])
        ).one()
        assert revision.author == "human:dakh"
        assert approval_id[:8] in (revision.reason or "") and "agent:assist" in (
            revision.reason or ""
        )
        assert _body(s, pid) == PATCH["new_body"]
        event = s.scalars(
            select(ActivityEventModel).where(ActivityEventModel.kind == "approval.resolved")
        ).one()
        assert event.payload["proposed_by"] == "agent:assist"
        assert event.payload["session_id"] == res.session_id


async def test_stale_proposal_expires(factory: sessionmaker[Session], pid: ProjectId) -> None:
    res = await _turn(factory, pid, _script(READY, _propose(("section_patch", PATCH))))

    with transactional(factory) as s:
        doc = doc_service.get(s, pid, "d/one")
        assert doc is not None and doc.row_id is not None
        doc_service.patch_section(
            s, project_id=pid, document_id=doc.row_id, anchor="cfg", new_body="Человек.\n",
            author="human:bob",
        )  # fmt: skip
        out = approval_service.resolve(
            s, pid, res.proposals[0], decision="approve", resolved_by="human:dakh"
        )
        assert out["approval"]["status"] == "expired"
        assert _body(s, pid) == "Человек.\n"


async def test_op_outside_lens_or_mode_is_rejected(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    patch = _propose(("section_patch", PATCH))
    discuss = _script(READY, patch, ANSWER)
    await _turn(factory, pid, discuss, mode=AssistMode.DISCUSS)
    assert "'propose' сейчас недоступно" in discuss.calls[2]["messages"][-1]["content"]

    lens = _script(READY, _propose(("adr_create", {"title": "T"})), ANSWER)
    await _turn(factory, pid, lens)
    assert "Операция 'adr_create' недоступна" in lens.calls[2]["messages"][-1]["content"]

    role = _script(READY, _propose(("question_update", {"context": "c"})), ANSWER)
    with _token("reader"):  # свой вопрос: reader ведёт ход, но предлагает только ответ
        await _turn(
            factory, pid, role, target=Q1,
            caller=Caller("human:alice", "reader", frozenset({"alice"})),
        )  # fmt: skip
    repair = role.calls[2]["messages"][-1]["content"]
    assert "Операция 'question_update' недоступна; допустимы: question_answer." in repair

    with transactional(factory) as s:
        # вторая линия: сам модуль не верит набору, проверенному протоколом
        (out,) = _direct(s, pid, ("section_patch", PATCH), allowed_ops=("section_add",))
        assert (out.outcome, out.approval_id) == ("rejected", None)
        assert "section_add" in out.detail
        assert _approvals(s, pid) == []


def test_invalid_args_are_reported_per_proposal(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    with transactional(factory) as s:
        good, bad = _direct(
            s, pid, ("section_patch", PATCH), ("section_patch", {**PATCH, "anchor": "нет"})
        )
        assert (good.outcome, bad.outcome, bad.approval_id) == ("created", "rejected", None)
        assert "секции d/one#нет больше нет" in bad.detail
        assert [a["approval_id"] for a in _approvals(s, pid)] == [good.approval_id]
        error = _thread(s)[-1]
        assert error.kind == "error" and bad.detail in error.body
        assert error.payload_json == {"code": "rejected", "op": "section_patch", "retryable": False}


async def test_rejected_proposal_gets_one_repair_and_writes_nothing_before_it(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    mixed = _propose(("section_patch", PATCH), ("section_patch", {**PATCH, "anchor": "нет"}))
    adapter = _script(READY, mixed, mixed)
    res = await _turn(factory, pid, adapter)

    assert "секции d/one#нет больше нет" in adapter.calls[2]["messages"][-1]["content"]
    kinds = [m.kind.value for m in res.messages]
    # первая попытка откатилась целиком: одно предложение и одна ошибка, не по два
    assert (kinds.count("proposal"), kinds.count("error")) == (1, 1)
    assert (res.stopped, len(res.proposals)) == ("answered", 1)
    with transactional(factory, commit=False) as s:
        assert len(_approvals(s, pid)) == 1
        row = s.scalars(select(AssistTurnModel)).one()
        assert (row.repairs, row.invalid_actions) == (1, 1)


def test_max_pending_caps_session(factory: sessionmaker[Session], pid: ProjectId) -> None:
    cap = _cfg().assist.max_pending
    drafts = [("section_patch", {**PATCH, "new_body": f"Вариант {i}.\n"}) for i in range(cap + 1)]
    with transactional(factory) as s:
        outcomes = [o.outcome for o in _direct(s, pid, *drafts)]
        assert outcomes == ["created"] * cap + ["max_pending"]
        (again,) = _direct(s, pid, ("section_patch", {**PATCH, "new_body": "Ещё.\n"}))
        assert (again.outcome, again.approval_id) == ("max_pending", None)
        assert len(_approvals(s, pid)) == cap
        last = _thread(s)[-1]
        assert (last.kind, as_json(last.payload_json)["code"]) == ("error", "max_pending")

        first = _approvals(s, pid)[-1]["approval_id"]
        approval_service.resolve(s, pid, first, decision="deny", resolved_by="human:dakh")
        (freed,) = _direct(s, pid, ("section_patch", {**PATCH, "new_body": "Ещё.\n"}))
        assert freed.outcome == "created"  # считаются ждущие, а не все предложения сессии


def test_duplicate_and_suppressed_outcomes(factory: sessionmaker[Session], pid: ProjectId) -> None:
    with transactional(factory) as s:
        (first,) = _direct(s, pid, ("section_patch", PATCH))
        (second,) = _direct(s, pid, ("section_patch", PATCH))
        assert (second.outcome, second.approval_id) == ("duplicate", first.approval_id)
        card = _thread(s)[-1]
        assert card.kind == "proposal"
        assert as_json(card.payload_json)["approval_id"] == first.approval_id
        assert as_json(card.payload_json)["outcome"] == "duplicate"
        assert proposals.pending_ids(s, s.scalars(select(AssistSessionModel)).one()) == [
            first.approval_id
        ]

        assert first.approval_id is not None
        approval_service.resolve(
            s, pid, first.approval_id, decision="deny", resolved_by="human:dakh"
        )
        (third,) = _direct(s, pid, ("section_patch", PATCH))
        assert (third.outcome, third.approval_id) == ("suppressed", None)
        note = _thread(s)[-1]
        assert (note.kind, as_json(note.payload_json)["code"]) == ("error", "suppressed")
        assert len(_approvals(s, pid)) == 1


def test_args_naming_closed_object_are_gated_before_the_op(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    """ASI-089: аргументы с чужим объектом проходят гейт предмета до preview: ошибка операции
    не подтверждает тело, якорь или ссылку закрытого документа."""
    with transactional(factory) as s:
        doc = doc_service.create(
            s, project_id=pid, doc_key="vault", title="V", type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE, author="human:alice", owner="human:alice",
            reindex=False, sensitivity=Sensitivity.RESTRICTED,
        )  # fmt: skip
        assert doc.row_id is not None
        doc_service.add_section(
            s, project_id=pid, document_id=doc.row_id, anchor="s", heading="S", level=2,
            position=0, body="ТАЙНА\n", author="human:alice",
        )  # fmt: skip
        same, missing, about = _direct(
            s, pid,
            ("section_patch", {"doc_key": "vault", "anchor": "s", "new_body": "ТАЙНА\n"}),
            ("section_patch", {"doc_key": "vault", "anchor": "nope", "new_body": "x"}),
            ("question_create", {"title": "T", "question": "?", "about": ["section:vault#s"]}),
        )  # fmt: skip
        for out in (same, missing, about):
            assert (out.outcome, out.approval_id) == ("rejected", None)
            assert "нет изменений" not in out.detail and "больше нет" not in out.detail
            assert "закрыт" in out.detail
        assert _approvals(s, pid) == []


def test_subject_is_injected_for_question_create(
    factory: sessionmaker[Session], pid: ProjectId
) -> None:
    ask = {"title": "Какой формат?", "question": "JSON или YAML?"}
    with transactional(factory) as s:
        (out,) = _direct(s, pid, ("question_create", ask))
        assert out.outcome == "created"
        (approval,) = _approvals(s, pid)
        assert approval["payload"]["args"] == {**ask, "about": ["document:d/one"]}

        explicit = {**ask, "title": "Другой", "about": ["task:ASI-001"]}
        _direct(s, pid, ("question_create", explicit))
        assert _approvals(s, pid)[0]["payload"]["args"]["about"] == ["task:ASI-001"]


def test_subject_table_fills_only_missing_ids_on_matching_lens() -> None:
    def info(kind: str, ref: str) -> TargetInfo:
        return TargetInfo(kind, ref, None, "t", None, f"{kind}:{ref}")

    fill = proposals._with_subject
    q = info("question", "Q-001")
    assert fill("question_answer", {"chosen_option": 1}, q) == {
        "question_id": "Q-001",
        "chosen_option": 1,
    }
    assert fill("question_answer", {"question_id": "Q-002"}, q) == {"question_id": "Q-002"}
    assert fill("adr_create", {"title": "T"}, q) == {"title": "T", "resolves": ["question:Q-001"]}
    assert fill("adr_create", {"title": "T"}, info("document", "d/one")) == {"title": "T"}
    assert fill("task_update", {}, q) == {}
    assert fill("section_patch", {"new_body": "x"}, info("section", "d/one#cfg")) == {
        "doc_key": "d/one",
        "anchor": "cfg",
        "new_body": "x",
    }
    assert fill("revision_annotate", {}, info("revision", "01A..01B")) == {"revision_id": "01B"}
