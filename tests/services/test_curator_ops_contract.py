"""ASI-032 (RFC 37 §14.3, §22.2): контракт операций реестра CURATOR_OPS.

Каждая операция обязана иметь кейс: новая запись реестра без кейса роняет
``test_every_registered_op_has_a_case``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import (
    DocumentStatus,
    DocumentType,
    EntityKind,
    Priority,
    QuestionLinkKind,
    QuestionRelation,
    TaskType,
)
from cod_doc.domain.ids import ProjectId
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import ActivityEventModel, PlanModel, PlanSectionModel, ProjectModel
from cod_doc.services import (
    adr_service,
    approval_service,
    comment_service,
    doc_service,
    doc_tree_service,
    finding_service,
    question_service,
    revision_service,
    story_service,
    task_service,
)
from cod_doc.services.curator_ops import CURATOR_OPS, ApplyContext, CuratorOpError
from cod_doc.services.finding_service import FindingSeed
from tests._roles import role

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

Args = dict[str, Any]
_BODY = "См. [гайд](old.md).\n"


@dataclass(frozen=True)
class Case:
    op: str
    seed: Callable[[Session, ProjectId], Args]  # создаёт предмет, возвращает валидные args
    # правка «человеком» после предложения; None у head_kind="none"
    disturb: Callable[[Session, ProjectId, Args], object] | None
    owner_event: str  # kind события сервиса-владельца
    bad_args: Args  # preview обязан бросить CuratorOpError


def _project(session: Session) -> ProjectId:
    now = datetime.now(UTC)
    project = ProjectModel(slug="p", title="P", root_path="/tmp/p", config_json={})
    project.created = now
    project.updated = now
    session.add(project)
    session.flush()
    return project.row_id


def _doc(session: Session, pid: ProjectId) -> int:
    doc = doc_service.create(
        session,
        project_id=pid,
        doc_key="guide",
        type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE,
        title="Guide",
        owner="human:test",
        author="human:test",
    )
    assert doc.row_id is not None
    for position, anchor in enumerate(("setup", "usage")):
        doc_service.add_section(
            session,
            project_id=pid,
            document_id=doc.row_id,
            anchor=anchor,
            heading=anchor.title(),
            level=2,
            position=position,
            body=_BODY,
            author="human:test",
        )
    return doc.row_id


def _patch(session: Session, pid: ProjectId, anchor: str, body: str) -> None:
    doc = doc_service.get(session, pid, "guide")
    assert doc is not None and doc.row_id is not None
    doc_service.patch_section(
        session,
        project_id=pid,
        document_id=doc.row_id,
        anchor=anchor,
        new_body=body,
        author="human:other",
    )


def _seed_link_retarget(session: Session, pid: ProjectId) -> Args:
    _doc(session, pid)
    return {"doc_key": "guide", "anchor": "setup", "old": "old.md", "new": "new.md"}


def _seed_section_patch(session: Session, pid: ProjectId) -> Args:
    _doc(session, pid)
    return {"doc_key": "guide", "anchor": "setup", "new_body": "Новое тело.\n"}


def _seed_section_add(session: Session, pid: ProjectId) -> Args:
    _doc(session, pid)
    return {"doc_key": "guide", "heading": "Новая секция", "body": "Текст.\n"}


def _add_section(session: Session, pid: ProjectId, anchor: str) -> None:
    doc = doc_service.get(session, pid, "guide")
    assert doc is not None and doc.row_id is not None
    doc_service.add_section(
        session,
        project_id=pid,
        document_id=doc.row_id,
        anchor=anchor,
        heading=anchor.title(),
        level=2,
        position=99,
        body="Чужая секция.\n",
        author="human:other",
    )


def _nodes(session: Session, pid: ProjectId) -> list[str]:
    return [n.node_key for n in doc_tree_service.list_nodes(session, pid) if not n.is_inbox]


def _seed_doc_set_node(session: Session, pid: ProjectId) -> Args:
    _doc(session, pid)
    doc_tree_service.init_tree(session, project_id=pid, author="system:init")
    return {"doc_key": "guide", "node_key": _nodes(session, pid)[0]}


def _disturb_doc_set_node(session: Session, pid: ProjectId, args: Args) -> None:
    doc_tree_service.assign(
        session,
        project_id=pid,
        doc_key=args["doc_key"],
        node_key=_nodes(session, pid)[1],
        author="human:other",
    )


def _link(session: Session, pid: ProjectId, question_id: str, ref: str) -> None:
    question_service.link(
        session,
        project_id=pid,
        question_id=question_id,
        to_kind=QuestionLinkKind.CODE,
        to_ref=ref,
        relation=QuestionRelation.ABOUT,
        author="human:other",
    )


def _seed_question_link_retarget(session: Session, pid: ProjectId) -> Args:
    question = question_service.create(
        session, project_id=pid, title="Где код?", question="Куда переехал?", author="human:t"
    )
    _link(session, pid, question.question_id, "old/a.py")
    return {
        "question_id": question.question_id,
        "to_kind": "code",
        "relation": "about",
        "old": "old/a.py",
        "new": "new/a.py",
    }


def _question(session: Session, pid: ProjectId, *, options: bool = False) -> str:
    created = question_service.create(
        session,
        project_id=pid,
        title="Какой формат?",
        question="Какой формат выбрать?",
        author="human:t",
        options=[("A", "первый")] if options else (),
    )
    return created.question_id


def _touch_question(session: Session, pid: ProjectId, args: Args) -> None:
    question_service.update(
        session,
        project_id=pid,
        question_id=args["question_id"],
        context="правка человека",
        author="human:other",
    )


def _seed_question_update(session: Session, pid: ProjectId) -> Args:
    return {"question_id": _question(session, pid), "question": "Уточнённая формулировка?"}


def _seed_question_option_add(session: Session, pid: ProjectId) -> Args:
    return {"question_id": _question(session, pid), "title": "B", "body": "второй"}


def _seed_question_option_update(session: Session, pid: ProjectId) -> Args:
    return {"question_id": _question(session, pid, options=True), "position": 1, "title": "A2"}


def _seed_question_answer(session: Session, pid: ProjectId) -> Args:
    return {"question_id": _question(session, pid, options=True), "chosen_option": 1}


def _adr(session: Session, pid: ProjectId) -> str:
    return adr_service.create(
        session, project_id=pid, title="Решение", context="ctx", author="human:t"
    ).adr_id


def _seed_adr_update(session: Session, pid: ProjectId) -> Args:
    return {"adr_id": _adr(session, pid), "decision": "Берём A."}


def _disturb_adr(session: Session, pid: ProjectId, args: Args) -> None:
    adr_service.update(
        session, project_id=pid, adr_id=args["adr_id"], context="правка", author="human:other"
    )


def _seed_relate(session: Session, pid: ProjectId) -> Args:
    _doc(session, pid)
    return {
        "from_ref": f"question:{_question(session, pid)}",
        "type": "about",
        "to_ref": "document:guide",
    }


def _plan(session: Session, pid: ProjectId) -> tuple[int, int]:
    now = datetime.now(UTC)
    plan = PlanModel(project_id=pid, scope="p-plan", created=now, last_updated=now)
    session.add(plan)
    session.flush()
    section = PlanSectionModel(
        plan_id=plan.row_id, letter="A", title="Core", slug="A-Core", position=0
    )
    session.add(section)
    session.flush()
    return plan.row_id, section.row_id


def _task(session: Session, pid: ProjectId, task_id: str, title: str) -> str:
    plan_id, section_id = _plan_ids(session, pid)
    task_service.create(
        session,
        project_id=pid,
        plan_id=plan_id,
        section_id=section_id,
        title=title,
        type=TaskType.FEATURE,
        priority=Priority.MEDIUM,
        author="human:t",
        task_id=task_id,
        description="старое описание",
        acceptance="старая приёмка",
    )
    return task_id


def _plan_ids(session: Session, pid: ProjectId) -> tuple[int, int]:
    plan = session.execute(
        select(PlanModel).where(PlanModel.project_id == pid)
    ).scalar_one_or_none()
    if plan is None:
        return _plan(session, pid)
    section = session.execute(
        select(PlanSectionModel).where(PlanSectionModel.plan_id == plan.row_id)
    ).scalar_one()
    return plan.row_id, section.row_id


def _seed_task_create(session: Session, pid: ProjectId) -> Args:
    _plan(session, pid)
    return {
        "plan_scope": "p-plan",
        "section_letter": "A",
        "title": "Новая задача",
        "type": "feature",
        "priority": "high",
        "description": "Описание новой задачи",
        "acceptance": "- [ ] приёмка новой задачи",
    }


def _seed_task_update(session: Session, pid: ProjectId) -> Args:
    return {
        "task_id": _task(session, pid, "PLN-001", "Первая"),
        "description": "новое описание",
        "acceptance": "новая приёмка",
    }


def _seed_task_add_dependency(session: Session, pid: ProjectId) -> Args:
    _task(session, pid, "PLN-001", "Первая")
    _task(session, pid, "PLN-002", "Вторая")
    return {"task_id": "PLN-002", "blocker_task_id": "PLN-001", "note": "нужен API первой"}


def _finding(session: Session, pid: ProjectId) -> str:
    finding_service.ingest_findings(
        session,
        project_id=pid,
        source_run_id="run-1",
        seeds=[
            FindingSeed(
                fingerprint="fp1",
                source="routine",
                source_ref="doc_node_health",
                title="gap",
                severity="minor",
            )
        ],
    )
    session.flush()
    return str(finding_service.list_findings(session, pid)[0]["finding_uid"])


def _task_revision(session: Session, pid: ProjectId) -> tuple[str, str]:
    plan_id, section_id = _plan(session, pid)
    created = task_service.create(
        session,
        project_id=pid,
        plan_id=plan_id,
        section_id=section_id,
        title="Задача",
        type=TaskType.FEATURE,
        priority=Priority.MEDIUM,
        author="human:t",
    )
    assert created.row_id is not None
    head = revision_service.head_for_entity(
        session, EntityKind.TASK, created.row_id, project_id=pid
    )
    assert head is not None
    return head, created.task_id


def _seed_story_add_criterion(session: Session, pid: ProjectId) -> Args:
    story_service.create(
        session,
        project_id=pid,
        story_id="US-001",
        acted_by=role(session, pid, "user"),
        narrative="хочу войти",
        priority=Priority.MEDIUM,
        author="human:t",
    )
    return {"story_id": "US-001", "criterion": "Вход занимает секунду"}


def _seed_scenario_create(session: Session, pid: ProjectId) -> Args:
    return {
        "title": "Вход по паролю",
        "kind": "happy_path",
        "preconditions": "Пользователь существует",
        "steps": ["Открыть форму", "Ввести пароль"],
        "expected": "Вход выполнен",
        "group_key": "login",
    }


def _seed_finding_dismiss(session: Session, pid: ProjectId) -> Args:
    return {"finding_uid": _finding(session, pid), "reason": "шум, не работа"}


def _seed_revision_annotate(session: Session, pid: ProjectId) -> Args:
    return {
        "revision_id": _task_revision(session, pid)[0],
        "summary": "Создана задача",
        "questions": ["Зачем она нужна?"],
    }


CONTRACT_CASES: dict[str, Case] = {
    "link_retarget": Case(
        op="link_retarget",
        seed=_seed_link_retarget,
        disturb=lambda s, pid, a: _patch(s, pid, a["anchor"], _BODY + "Правка человека.\n"),
        owner_event="doc.section_updated",
        bad_args={"doc_key": "guide", "anchor": "нет", "old": "old.md", "new": "new.md"},
    ),
    "section_patch": Case(
        op="section_patch",
        seed=_seed_section_patch,
        disturb=lambda s, pid, a: _patch(s, pid, a["anchor"], _BODY + "Правка человека.\n"),
        owner_event="doc.section_updated",
        bad_args={"doc_key": "guide", "anchor": "нет", "new_body": "x"},
    ),
    "section_add": Case(
        op="section_add",
        seed=_seed_section_add,
        disturb=lambda s, pid, a: _add_section(s, pid, "other"),
        owner_event="doc.section_added",
        bad_args={"doc_key": "нет", "heading": "H", "body": "b"},
    ),
    "doc_set_node": Case(
        op="doc_set_node",
        seed=_seed_doc_set_node,
        disturb=_disturb_doc_set_node,
        owner_event="doc.node_changed",
        bad_args={"doc_key": "нет", "node_key": "x"},
    ),
    "question_link_retarget": Case(
        op="question_link_retarget",
        seed=_seed_question_link_retarget,
        disturb=lambda s, pid, a: _link(s, pid, a["question_id"], "other/b.py"),
        owner_event="question.linked",
        bad_args={
            "question_id": "Q-999",
            "to_kind": "code",
            "relation": "about",
            "old": "old/a.py",
            "new": "new/a.py",
        },
    ),
    "question_create": Case(
        op="question_create",
        seed=lambda s, pid: {
            "title": "Куда?",
            "question": "Куда класть?",
            "context": "Контекст вопроса",
            "owner": "human:reader",
            "priority": "high",
            "options": [{"title": "A", "body": "Тело варианта"}],
            "about": ["document:guide"],
        },
        disturb=None,
        owner_event="question.created",
        bad_args={"title": " ", "question": "q"},
    ),
    "question_update": Case(
        op="question_update",
        seed=_seed_question_update,
        disturb=_touch_question,
        owner_event="question.updated",
        bad_args={"question_id": "Q-999", "question": "x"},
    ),
    "question_option_add": Case(
        op="question_option_add",
        seed=_seed_question_option_add,
        disturb=_touch_question,
        owner_event="question.option_added",
        bad_args={"question_id": "Q-999", "title": "x"},
    ),
    "question_option_update": Case(
        op="question_option_update",
        seed=_seed_question_option_update,
        disturb=_touch_question,
        owner_event="question.option_updated",
        bad_args={"question_id": "Q-999", "position": 1, "title": "x"},
    ),
    "question_answer": Case(
        op="question_answer",
        seed=_seed_question_answer,
        disturb=_touch_question,
        owner_event="question.resolved",
        bad_args={"question_id": "Q-999", "resolution": "x"},
    ),
    "adr_create": Case(
        op="adr_create",
        seed=lambda s, pid: {"title": "Решение", "decision": "Берём A."},
        disturb=None,
        owner_event="adr.created",
        bad_args={"title": "", "decision": "x"},
    ),
    "adr_update": Case(
        op="adr_update",
        seed=_seed_adr_update,
        disturb=_disturb_adr,
        owner_event="adr.updated",
        bad_args={"adr_id": "ADR-999", "decision": "x"},
    ),
    "relate": Case(
        op="relate",
        seed=_seed_relate,
        disturb=None,
        owner_event="relation.added",
        bad_args={"from_ref": "question:Q-999", "type": "about", "to_ref": "document:guide"},
    ),
    "task_create": Case(
        op="task_create",
        seed=_seed_task_create,
        disturb=None,
        owner_event="task.created",
        bad_args={
            "plan_scope": "нет",
            "section_letter": "A",
            "title": "T",
            "type": "feature",
            "priority": "high",
        },
    ),
    "task_update": Case(
        op="task_update",
        seed=_seed_task_update,
        disturb=lambda s, pid, a: task_service.update_acceptance(
            s, project_id=pid, task_id=a["task_id"], new_acceptance="чужая", author="human:other"
        ),
        owner_event="task.description_updated",
        bad_args={"task_id": "PLN-999", "description": "x"},
    ),
    "task_add_dependency": Case(
        op="task_add_dependency",
        seed=_seed_task_add_dependency,
        disturb=lambda s, pid, a: task_service.update_description(
            s, project_id=pid, task_id=a["task_id"], new_description="чужое", author="human:other"
        ),
        owner_event="task.dependency_added",
        bad_args={"task_id": "PLN-998", "blocker_task_id": "PLN-997", "note": "n"},
    ),
    "story_add_criterion": Case(
        op="story_add_criterion",
        seed=_seed_story_add_criterion,
        disturb=lambda s, pid, a: story_service.add_criterion(
            s, project_id=pid, story_id=a["story_id"], criterion="чужой", author="human:other"
        ),
        owner_event="story.criterion_added",
        bad_args={"story_id": "US-999", "criterion": "x"},
    ),
    "scenario_create": Case(
        op="scenario_create",
        seed=_seed_scenario_create,
        disturb=None,
        owner_event="scenario.created",
        bad_args={"title": "T", "kind": "happy_path", "preconditions": "p", "expected": "e"},
    ),
    "finding_dismiss": Case(
        op="finding_dismiss",
        seed=_seed_finding_dismiss,
        disturb=lambda s, pid, a: finding_service.dismiss_finding(
            s, project_id=pid, finding_uid=a["finding_uid"], author="human:other"
        ),
        owner_event="finding.dismissed",
        bad_args={"finding_uid": "нет", "reason": "x"},
    ),
    "revision_annotate": Case(
        op="revision_annotate",
        seed=_seed_revision_annotate,
        disturb=None,
        owner_event="revision.annotated",
        bad_args={"revision_id": "нет", "summary": "x"},
    ),
}

_CASES = pytest.mark.parametrize("case", CONTRACT_CASES.values(), ids=list(CONTRACT_CASES))


def _propose(session: Session, pid: ProjectId, case: Case, args: Args, **kwargs: Any) -> str:
    op = CURATOR_OPS[case.op]
    result = approval_service.request_doc_patch(
        session,
        pid,
        op=case.op,
        args=args,
        diff=op.preview(session, pid, args),
        rationale="контракт",
        base_revision_id=op.head(session, pid, args),
        **kwargs,
    )
    assert result.approval is not None
    return result.approval.approval_id


def test_every_registered_op_has_a_case() -> None:
    assert set(CURATOR_OPS) == set(CONTRACT_CASES)
    assert all(name == case.op for name, case in CONTRACT_CASES.items())


def test_every_op_declares_head_kind_and_preview() -> None:
    for name, op in CURATOR_OPS.items():
        assert op.head_kind in {"revision", "token", "none"}, name
        assert callable(op.preview), name
        assert isinstance(op.subject_keys, tuple), name


@_CASES
def test_preview_is_a_nonempty_diff_and_writes_nothing(
    engine_with_schema: Engine, case: Case
) -> None:
    op = CURATOR_OPS[case.op]
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = case.seed(session, pid)
        assert set(op.subject_keys) <= set(args)
        head = op.head(session, pid, args)

        assert op.preview(session, pid, args).strip()

        assert op.head(session, pid, args) == head
        with pytest.raises(CuratorOpError):
            op.preview(session, pid, case.bad_args)


@_CASES
def test_approval_applies_as_the_approver_and_moves_the_head(
    engine_with_schema: Engine, case: Case
) -> None:
    op = CURATOR_OPS[case.op]
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = case.seed(session, pid)
        before = op.head(session, pid, args)
        approval_id = _propose(session, pid, case, args)

        result = approval_service.resolve(
            session, pid, approval_id, decision="approve", resolved_by="human:dakh"
        )

        assert result["approval"]["status"] == "approved"
        session.flush()  # autoflush=False: иначе запрос не увидит событие последней мутации
        events = session.execute(
            select(ActivityEventModel).where(
                ActivityEventModel.kind == case.owner_event,
                ActivityEventModel.actor_id == "human:dakh",
            )
        ).scalars()
        assert list(events), f"нет события {case.owner_event} от одобрившего"
        after = op.head(session, pid, args)
        if op.head_kind == "none":
            assert before is None and after is None
        else:
            assert after is not None and after != before
        if op.head_kind == "revision":
            assert after is not None
            revision = revision_service.get(session, after, project_id=pid)
            assert revision is not None and approval_id[:8] in (revision.reason or "")


@_CASES
def test_a_stale_base_expires_the_approval(engine_with_schema: Engine, case: Case) -> None:
    if CURATOR_OPS[case.op].head_kind == "none":
        assert case.disturb is None
        return
    assert case.disturb is not None
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = case.seed(session, pid)
        approval_id = _propose(session, pid, case, args)
        case.disturb(session, pid, args)

        result = approval_service.resolve(
            session, pid, approval_id, decision="approve", resolved_by="human:dakh"
        )

        assert result["approval"]["status"] == "expired"
        assert result["applied"] is None
        assert str(result["approval"]["decision_comment"]).startswith("stale_base")


def test_apply_reason_names_approval_and_proposer(engine_with_schema: Engine) -> None:
    case = CONTRACT_CASES["link_retarget"]
    op = CURATOR_OPS[case.op]
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = case.seed(session, pid)
        approval_id = _propose(session, pid, case, args, requested_by="agent:assist")

        approval_service.resolve(
            session, pid, approval_id, decision="approve", resolved_by="human:dakh"
        )

        head = op.head(session, pid, args)
        assert head is not None
        revision = revision_service.get(session, head, project_id=pid)
        assert revision is not None and revision.reason is not None
        assert approval_id[:8] in revision.reason
        assert "agent:assist" in revision.reason
        assert "curator" not in revision.reason


def _comment(session: Session, pid: ProjectId, doc_key: str, anchor: str | None = "setup") -> int:
    doc = doc_service.get(session, pid, doc_key)
    assert doc is not None and doc.row_id is not None
    return comment_service.create(
        session, project_id=pid, document_id=doc.row_id, body=f"Поправить {anchor}",
        author="human:test", anchor=anchor,
    ).row_id  # fmt: skip


def _comment_status(session: Session, pid: ProjectId, cid: int) -> str:
    c = comment_service.get(session, cid, project_id=pid)
    assert c is not None
    return c.status


def test_section_patch_marks_comments_applied(engine_with_schema: Engine) -> None:
    """ASI-063: учтённые правкой комментарии закрываются применением, не веб-маршрутом."""
    case = CONTRACT_CASES["section_patch"]
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = case.seed(session, pid)
        c1, c2, untouched = (_comment(session, pid, "guide") for _ in range(3))
        other = doc_service.create(
            session, project_id=pid, doc_key="other", type=DocumentType.GUIDE,
            status=DocumentStatus.ACTIVE, title="Other", owner="human:test", author="human:test",
        )  # fmt: skip
        foreign = _comment(session, pid, other.doc_key, anchor=None)
        with_ids = {**args, "comment_ids": [c1, c2, foreign]}
        assert approval_service.doc_patch_fingerprint(
            "section_patch", with_ids
        ) == approval_service.doc_patch_fingerprint("section_patch", args)
        approval_id = _propose(session, pid, case, with_ids)
        assert {_comment_status(session, pid, c) for c in (c1, c2)} == {"open"}

        result = approval_service.resolve(
            session, pid, approval_id, decision="approve", resolved_by="human:dakh"
        )

        assert result["approval"]["status"] == "approved"
        assert [_comment_status(session, pid, c) for c in (c1, c2)] == ["applied", "applied"]
        assert _comment_status(session, pid, untouched) == "open"
        assert _comment_status(session, pid, foreign) == "open"  # чужой документ
        session.flush()
        actors = session.execute(
            select(ActivityEventModel.actor_id).where(
                ActivityEventModel.kind == "comment.status_changed"
            )
        ).scalars()
        assert list(actors) == ["human:dakh", "human:dakh"]

        # без comment_ids — прежнее поведение: комментарии не трогаются
        plain = {**args, "anchor": "usage"}
        approval_service.resolve(
            session, pid, _propose(session, pid, case, plain), decision="approve",
            resolved_by="human:dakh",
        )  # fmt: skip
        assert _comment_status(session, pid, untouched) == "open"


def test_missing_required_args_raise_curator_op_error_not_key_error(
    engine_with_schema: Engine,
) -> None:
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        for name, op in CURATOR_OPS.items():
            for call in (
                lambda op=op: op.preview(session, pid, {}),
                lambda op=op: op.apply(session, pid, {}, "human:t", ApplyContext()),
                lambda op=op: op.head(session, pid, {}),
            ):
                try:
                    call()
                except CuratorOpError:
                    pass
                except KeyError as exc:  # pragma: no cover - это и ловим
                    pytest.fail(f"{name}: KeyError {exc}")


def _leaves(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for v in value.values():
            yield from _leaves(v)
    elif isinstance(value, list):
        for v in value:
            yield from _leaves(v)
    elif value is not None:
        yield str(value).strip()


#: Аргументы, которые apply пишет, а preview намеренно не показывает: op -> {ключ: почему}.
PREVIEW_EXCLUSIONS: dict[str, dict[str, str]] = {}


@_CASES
def test_preview_shows_every_value_apply_writes(engine_with_schema: Engine, case: Case) -> None:
    op = CURATOR_OPS[case.op]
    with transactional(make_session_factory(engine_with_schema)) as session:
        pid = _project(session)
        args = case.seed(session, pid)
        diff = op.preview(session, pid, args)
        excluded = PREVIEW_EXCLUSIONS.get(case.op, {})
        for key, value in args.items():
            if key in op.subject_keys or key in excluded:
                continue
            for leaf in _leaves(value):
                assert leaf in diff, f"{case.op}: {key}={leaf!r} не виден в preview"
