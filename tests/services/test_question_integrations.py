"""OQM-005: open questions wired into search, context_get, the curator card and tasks."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, update

from cod_doc.domain.entities import (
    DocumentStatus,
    DocumentType,
    Priority,
    QuestionLinkKind,
    QuestionRelation,
    TaskType,
)
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    OpenQuestionModel,
    PlanModel,
    PlanSectionModel,
    ProjectModel,
    RelationModel,
    TaskModel,
)
from cod_doc.services import (
    context_service,
    curator_service,
    doc_service,
    question_service,
    relation_service,
    routine_service,
    task_service,
)

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.orm import Session

AUTHOR = "human:test"


@pytest.fixture
def factory(engine_with_schema):  # type: ignore[no-untyped-def]
    return make_session_factory(engine_with_schema)


def _seed(session: Session, root: Path) -> int:
    now = datetime.now(UTC)
    proj = ProjectModel(slug="oq", title="P", root_path=str(root), config_json={})
    proj.created = now
    proj.updated = now
    session.add(proj)
    session.flush()
    pid = proj.row_id
    plan = PlanModel(project_id=pid, scope="oq-plan", created=now, last_updated=now)
    session.add(plan)
    session.flush()
    sec = PlanSectionModel(plan_id=plan.row_id, letter="A", title="S", slug="A-S", position=0)
    session.add(sec)
    session.flush()
    for task_id, title in (("PAY-001", "Integrate provider"), ("PAY-002", "Compare fees")):
        task_service.create(
            session,
            project_id=pid,
            plan_id=plan.row_id,
            section_id=sec.row_id,
            task_id=task_id,
            title=title,
            type=TaskType.FEATURE,
            priority=Priority.MEDIUM,
            author=AUTHOR,
        )
    doc = doc_service.create(
        session,
        project_id=pid,
        doc_key="docs/billing",
        title="Billing",
        type=DocumentType.MODULE_SPEC,
        status=DocumentStatus.ACTIVE,
        owner="core",
        author=AUTHOR,
    )
    assert doc.row_id is not None
    doc_service.add_section(
        session,
        project_id=pid,
        document_id=doc.row_id,
        anchor="providers",
        heading="Providers",
        level=2,
        position=0,
        body="text",
        author=AUTHOR,
    )
    return pid


def _q(session: Session, pid: int, title: str, **kw: Any) -> str:
    return question_service.create(
        session, project_id=pid, title=title, question="?", author=AUTHOR, **kw
    ).question_id


def _link(session: Session, pid: int, qid: str, kind: QuestionLinkKind, ref: str) -> None:
    question_service.link(
        session,
        project_id=pid,
        question_id=qid,
        to_kind=kind,
        to_ref=ref,
        relation=QuestionRelation.ABOUT,
        author=AUTHOR,
    )


# --------------------------------------------------------------------------- #
# context_get hints                                                            #
# --------------------------------------------------------------------------- #


def test_context_hints_linked_first_then_urgent_capped(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
        on_section = _q(session, pid, "про секцию")
        _link(session, pid, on_section, QuestionLinkKind.SECTION, "docs/billing#providers")
        on_doc = _q(session, pid, "про документ")
        _link(session, pid, on_doc, QuestionLinkKind.DOCUMENT, "docs/billing")
        closed = _q(session, pid, "закрыт")
        _link(session, pid, closed, QuestionLinkKind.DOCUMENT, "docs/billing")
        question_service.drop(
            session, project_id=pid, question_id=closed, author=AUTHOR, resolution="x"
        )
        high = _q(session, pid, "срочный", priority=Priority.HIGH)
        critical = _q(session, pid, "горит", priority=Priority.CRITICAL)
        _q(session, pid, "обычный")

        packet = context_service.context_get(session, pid, "document", "docs/billing")
        l0 = context_service.context_get(session, pid, "document", "docs/billing", depth="L0")
        task_packet = context_service.context_get(session, pid, "task", "PAY-001")

    hints = packet["hints"]["open_questions"]
    assert [h["question_id"] for h in hints] == [on_section, on_doc, critical]
    assert [h["relation"] for h in hints] == ["about", "about", None]
    assert l0["hints"]["open_questions"] == []
    assert [h["question_id"] for h in task_packet["hints"]["open_questions"]] == [
        critical,
        high,
    ]


# --------------------------------------------------------------------------- #
# curator card                                                                 #
# --------------------------------------------------------------------------- #


def test_curator_card_lists_broken_links_and_stale_questions(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    master = tmp_path / "MASTER.md"
    master.write_text("# M\n", encoding="utf-8")
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
        broken = _q(session, pid, "битая ссылка")
        _link(session, pid, broken, QuestionLinkKind.CODE, "gone.py")
        question_service.verify_links(session, project_id=pid)
        old = _q(session, pid, "давний", priority=Priority.HIGH)
        session.execute(
            update(OpenQuestionModel)
            .where(OpenQuestionModel.question_id == old)
            .values(last_updated=datetime.now(UTC) - timedelta(days=45))
        )
        card = curator_service.next(
            session,
            project_id=pid,
            root_path=tmp_path,
            master_path=master,
            project_slug="oq",
            skip_links=True,
            limit=50,
        )

    questions = card["card"]["questions"]
    assert [b["question_id"] for b in questions["broken_links"]] == [broken]
    assert [s["question_id"] for s in questions["stale"]] == [old]
    assert card["meta"]["counts"]["question_links"] == 1
    assert card["meta"]["counts"]["questions_stale"] == 1
    kinds = [(p["kind"], p["ref"]) for p in card["priority"]]
    assert ("question_link", f"{broken} → code:gone.py") in kinds
    assert ("question", old) in kinds
    # битая ссылка вопроса ранжируется выше застоявшегося вопроса
    assert kinds.index(("question_link", f"{broken} → code:gone.py")) < kinds.index(
        ("question", old)
    )
    stale_item = next(p for p in card["priority"] if p["kind"] == "question")
    assert stale_item["suggested_action"] == f"cod-doc question show {old} -p oq"


# --------------------------------------------------------------------------- #
# reverse navigation                                                           #
# --------------------------------------------------------------------------- #


def test_linked_questions_include_sections_and_all_statuses(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
        a = _q(session, pid, "A")
        _link(session, pid, a, QuestionLinkKind.SECTION, "docs/billing#providers")
        _link(session, pid, a, QuestionLinkKind.DOCUMENT, "docs/billing")
        b = _q(session, pid, "B")
        _link(session, pid, b, QuestionLinkKind.DOCUMENT, "docs/billing")
        question_service.resolve(
            session, project_id=pid, question_id=a, author=AUTHOR, resolution="да"
        )
        found = question_service.linked_questions(
            session, pid, target_kind=QuestionLinkKind.DOCUMENT, target_ref="docs/billing"
        )
        other = question_service.linked_questions(
            session, pid, target_kind=QuestionLinkKind.DOCUMENT, target_ref="docs/bill"
        )
    assert [(f["question_id"], f["status"]) for f in found] == [(b, "open"), (a, "resolved")]
    assert other == []


def _relate(session: Session, pid: int, qid: str, type_: str, to_ref: str) -> None:
    relation_service.relate(
        session,
        project_id=pid,
        from_ref=f"question:{qid}",
        type=type_,
        to_ref=to_ref,
        author=AUTHOR,
    )


def _hints(session: Session, pid: int, kind: str, key: str) -> list[tuple[str, str | None]]:
    out = context_service.context_get(session, pid, kind, key)
    return [(q["question_id"], q["relation"]) for q in out["hints"]["open_questions"]]


def test_graph_edges_reach_context_hints(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """REL-019: вопрос, связанный через ``relate``, виден у задачи, документа и по секции."""
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
        a = _q(session, pid, "A", priority=Priority.LOW)
        b = _q(session, pid, "B", priority=Priority.LOW)
        c = _q(session, pid, "C", priority=Priority.LOW)
        _q(session, pid, "без связей", priority=Priority.LOW)
        _relate(session, pid, a, "blocks", "task:PAY-001")
        _relate(session, pid, b, "about", "document:docs/billing")
        _relate(session, pid, c, "about", "section:docs/billing#providers")

        assert _hints(session, pid, "task", "PAY-001") == [(a, "blocks")]
        assert _hints(session, pid, "task", "PAY-002") == []
        assert _hints(session, pid, "document", "docs/billing") == [(b, "about"), (c, "about")]


def test_question_linked_both_ways_is_listed_once(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """Из нескольких рёбер остаётся сильнейшее: блокировка не прячется за ``about``."""
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
        a = _q(session, pid, "A")
        _link(session, pid, a, QuestionLinkKind.TASK, "PAY-001")
        _relate(session, pid, a, "about", "task:PAY-001")
        _relate(session, pid, a, "blocks", "task:PAY-001")
        assert _hints(session, pid, "task", "PAY-001") == [(a, "blocks")]


def test_symmetric_graph_edge_reads_as_see_also(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """``relates_to`` хранит концы в порядке uid: вопрос бывает и источником, и целью."""
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
        ids = [_q(session, pid, f"Q{n}", priority=Priority.LOW) for n in range(3)]
        for qid in ids:
            _relate(session, pid, qid, "see_also", "task:PAY-001")
        # Все uid вопросов новее uid задачи: рёбра лежат как «задача → вопрос».
        sides = set(session.scalars(select(RelationModel.from_kind)))
        assert sides == {"task"}
        assert _hints(session, pid, "task", "PAY-001") == [(q, "see_also") for q in ids]


# --------------------------------------------------------------------------- #
# OQM-009: routine, OQM-010: answered by tasks                                 #
# --------------------------------------------------------------------------- #


def _curator(session: Session, pid: int, root: Path) -> dict[str, Any]:
    master = root / "MASTER.md"
    master.write_text("# M\n", encoding="utf-8")
    return curator_service.next(
        session,
        project_id=pid,
        root_path=root,
        master_path=master,
        project_slug="oq",
        skip_links=True,
        limit=50,
    )


def test_question_links_routine_stamps_broken_links_for_the_curator(  # type: ignore[no-untyped-def]
    factory, tmp_path: Path
) -> None:
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
        qid = _q(session, pid, "битая ссылка")
        _link(session, pid, qid, QuestionLinkKind.CODE, "gone.py")
        # до прогона рутины штампа нет — куратор молчит
        assert _curator(session, pid, tmp_path)["card"]["questions"]["broken_links"] == []

        routine_service.create(
            session, pid, name="ql", check_name="question_links", cron="15 1 * * *"
        )
        run = routine_service.run_now(session, pid, "ql")
        card = _curator(session, pid, tmp_path)

    assert run.status == "done"
    assert run.findings_count == 1
    assert [b["question_id"] for b in card["card"]["questions"]["broken_links"]] == [qid]


@pytest.mark.parametrize("on_finding", ["create_task", "update_existing_task"])
def test_question_links_routine_writes_plain_kinds_into_the_task(  # type: ignore[no-untyped-def]
    factory, tmp_path: Path, on_finding: str
) -> None:
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
        _link(session, pid, _q(session, pid, "битая"), QuestionLinkKind.CODE, "gone.py")
        routine_service.create(
            session,
            pid,
            name="ql",
            check_name="question_links",
            cron="15 1 * * *",
            on_finding=on_finding,
        )
        routine_service.run_now(session, pid, "ql")
        description = session.scalar(
            select(TaskModel.description).where(TaskModel.description.contains("gone.py"))
        )
    assert description is not None
    assert "'to_kind': 'code'" in description
    assert "QuestionLinkKind" not in description


def test_curator_suggests_resolving_when_every_addressing_task_is_done(  # type: ignore[no-untyped-def]
    factory, tmp_path: Path
) -> None:
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
        both = _q(session, pid, "обе задачи")
        one = _q(session, pid, "одна задача")
        dangling = _q(session, pid, "задачи нет в БД")
        for qid, task in ((both, "PAY-001"), (both, "PAY-002"), (one, "PAY-001")):
            question_service.link(
                session,
                project_id=pid,
                question_id=qid,
                to_kind=QuestionLinkKind.TASK,
                to_ref=task,
                relation=QuestionRelation.ADDRESSED_BY,
                author=AUTHOR,
            )
        question_service.link(
            session,
            project_id=pid,
            question_id=dangling,
            to_kind=QuestionLinkKind.TASK,
            to_ref="PAY-404",
            relation=QuestionRelation.ADDRESSED_BY,
            author=AUTHOR,
        )
        task_service.complete(session, task_id="PAY-001", author=AUTHOR, project_id=pid)
        partial = question_service.answered_by_tasks(session, pid)
        task_service.complete(session, task_id="PAY-002", author=AUTHOR, project_id=pid)
        full = question_service.answered_by_tasks(session, pid)
        card = _curator(session, pid, tmp_path)

    assert [a["question_id"] for a in partial] == [one]
    assert [(a["question_id"], a["tasks"]) for a in full] == [
        (both, ["PAY-001", "PAY-002"]),
        (one, ["PAY-001"]),
    ]
    items = [p for p in card["priority"] if p["kind"] == "question_answered"]
    assert [p["ref"] for p in items] == [both, one]
    assert items[0]["suggested_action"].startswith(f"cod-doc question resolve {both} -p oq")
    assert card["meta"]["counts"]["questions_answered"] == 2


def test_answered_by_tasks_counts_graph_edges(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """REL-020: ``addressed_by`` через ``relate`` — и для ответа, и против него."""
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
        done = _q(session, pid, "задача сделана")
        waiting = _q(session, pid, "задача не сделана")
        mixed = _q(session, pid, "прежняя сделана, из графа — нет")
        both = _q(session, pid, "одна задача обоими способами")
        for qid in (mixed, both):
            question_service.link(
                session,
                project_id=pid,
                question_id=qid,
                to_kind=QuestionLinkKind.TASK,
                to_ref="PAY-001",
                relation=QuestionRelation.ADDRESSED_BY,
                author=AUTHOR,
            )
        _relate(session, pid, done, "addressed_by", "task:PAY-001")
        _relate(session, pid, waiting, "addressed_by", "task:PAY-002")
        _relate(session, pid, mixed, "addressed_by", "task:PAY-002")
        _relate(session, pid, both, "addressed_by", "task:PAY-001")
        task_service.complete(session, task_id="PAY-001", author=AUTHOR, project_id=pid)
        found = question_service.answered_by_tasks(session, pid)
    assert [(a["question_id"], a["tasks"]) for a in found] == [
        (done, ["PAY-001"]),
        (both, ["PAY-001"]),
    ]


def test_list_linked_to_sees_graph_edges(factory, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    with transactional(factory) as session:
        pid = _seed(session, tmp_path)
        a = _q(session, pid, "граф")
        b = _q(session, pid, "оба способа")
        c = _q(session, pid, "секция")
        _relate(session, pid, a, "blocks", "task:PAY-001")
        _link(session, pid, b, QuestionLinkKind.TASK, "PAY-001")
        _relate(session, pid, b, "about", "task:PAY-001")
        _relate(session, pid, c, "about", "section:docs/billing#providers")

        def linked(kind: QuestionLinkKind, ref: str) -> list[str]:
            found = question_service.list_for_project(session, pid, linked_to=(kind, ref))
            return [q.question_id for q in found]

        assert linked(QuestionLinkKind.TASK, "PAY-001") == [a, b]
        assert linked(QuestionLinkKind.TASK, "PAY-002") == []
        assert linked(QuestionLinkKind.SECTION, "docs/billing#providers") == [c]
        assert linked(QuestionLinkKind.DOCUMENT, "docs/billing") == []
        assert linked(QuestionLinkKind.CODE, "app.py") == []
