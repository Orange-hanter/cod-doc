"""PCA-912: write-path activity-event coverage + error visibility.

Smoke-tests every service touched by ADO-040 to ensure that write operations
emit an activity event in the same transaction. Also verifies that emit errors
are not silently swallowed.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import (
    DocumentStatus,
    DocumentType,
    EntityKind,
    Priority,
    StoryLinkKind,
    StoryRelation,
    TaskStatus,
    TaskType,
    saved_row_id,
)
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import (
    ActivityEventModel,
    PlanModel,
    PlanSectionModel,
    ProjectModel,
)
from cod_doc.services import (
    activity_service,
    adr_service,
    approval_service,
    checkout_service,
    comment_service,
    commit_link_service,
    doc_service,
    doc_tree_service,
    question_service,
    repair_service,
    repo_index_service,
    task_doc_service,
    task_service,
)
from cod_doc.services.link_service import resolver as link_resolver
from cod_doc.services.story_service import crud as story_crud
from cod_doc.services.story_service import links as story_links
from tests._json import as_json
from tests._roles import role
from tests._task_scope import sole_project_id

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def _seed_project(session: Session, slug: str = "awp") -> ProjectId:
    now = datetime.now(UTC)
    proj = ProjectModel(slug=slug, title=slug.upper(), root_path=f"/tmp/{slug}", config_json={})
    proj.created = now
    proj.updated = now
    session.add(proj)
    session.flush()
    return proj.row_id


def _seed_plan(session: Session) -> tuple[ProjectId, int, int]:
    proj_id = _seed_project(session)
    plan = PlanModel(
        project_id=proj_id,
        scope="awp-plan",
        created=datetime.now(UTC),
        last_updated=datetime.now(UTC),
    )
    session.add(plan)
    session.flush()
    sec = PlanSectionModel(plan_id=plan.row_id, letter="A", title="Sec", slug="A-Sec", position=0)
    session.add(sec)
    session.flush()
    return proj_id, plan.row_id, sec.row_id


def _make_task(
    session: Session, proj_id: ProjectId, plan_id: int, sec_id: int, task_id: str
) -> int:
    t = task_service.create(
        session,
        project_id=proj_id,
        plan_id=plan_id,
        section_id=sec_id,
        task_id=task_id,
        title=f"Task {task_id}",
        type=TaskType.FEATURE,
        priority=Priority.MEDIUM,
        author="human:test",
    )
    assert t.task_id is not None
    return saved_row_id(t)


# --------------------------------------------------------------------------- #
# Helper semantics
# --------------------------------------------------------------------------- #


def test_actor_kind_for_author_derivation() -> None:
    assert activity_service._actor_kind_for_author("agent:run-X") == "agent"
    assert activity_service._actor_kind_for_author("agent-X") == "agent"
    assert activity_service._actor_kind_for_author("orchestrator-run-X") == "orchestrator"
    assert activity_service._actor_kind_for_author("human:dakh") == "human"
    assert activity_service._actor_kind_for_author("cli") == "cli"
    assert activity_service._actor_kind_for_author("mcp") == "system"


def test_emit_for_write_derives_actor_kind(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        ev = activity_service.emit_for_write(session, proj_id, "k", "agent:run-X", summary="x")
        assert ev.actor_kind == "agent"
        assert ev.actor_id == "agent:run-X"


def test_write_revision_and_emit_event_writes_both(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        proj_id = _seed_project(session)
        revision, event = activity_service.write_revision_and_emit_event(
            session,
            project_id=proj_id,
            entity_kind=EntityKind.DOCUMENT,
            entity_id=proj_id,
            author="human:test",
            diff='{"op": "test"}',
            reason="test",
            activity_kind="doc.tested",
            activity_scope_kind="doc",
            activity_scope_id="TEST",
            activity_summary="test event",
        )
        assert revision.revision_id is not None
        assert event.kind == "doc.tested"
        assert event.scope_id == "TEST"


def test_emit_error_is_not_swallowed_in_task_update_status(engine_with_schema) -> None:
    """An exception from activity_service.emit must bubble up (PCA-912)."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p, pl, s = _seed_plan(session)
        task = task_service.create(
            session,
            project_id=p,
            plan_id=pl,
            section_id=s,
            task_id="TSK-001",
            title="t",
            type=TaskType.FEATURE,
            priority=Priority.MEDIUM,
            author="human:test",
        )

    with (
        transactional(factory) as session,
        patch.object(activity_service, "emit", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError, match="boom"),
    ):
        task_service.update_status(
            session,
            task_id=task.task_id,
            new_status=TaskStatus.IN_PROGRESS,
            author="human:test",
            via_checkout=True,
            project_id=sole_project_id(session),
        )


# --------------------------------------------------------------------------- #
# Task service
# --------------------------------------------------------------------------- #


def test_task_create_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p, pl, s = _seed_plan(session)
        task_service.create(
            session,
            project_id=p,
            plan_id=pl,
            section_id=s,
            task_id="TSK-001",
            title="t",
            type=TaskType.FEATURE,
            priority=Priority.MEDIUM,
            author="human:test",
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "task.created")
        ).scalar_one()
        assert ev.scope_id == "TSK-001"


def test_task_update_status_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p, pl, s = _seed_plan(session)
        task = task_service.create(
            session,
            project_id=p,
            plan_id=pl,
            section_id=s,
            task_id="TSK-001",
            title="t",
            type=TaskType.FEATURE,
            priority=Priority.MEDIUM,
            author="human:test",
        )
        task_service.update_status(
            session,
            task_id=task.task_id,
            new_status=TaskStatus.IN_PROGRESS,
            author="human:test",
            via_checkout=True,
            project_id=sole_project_id(session),
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "task.status_changed")
        ).scalar_one()
        assert ev.payload["new_status"] in ("in_progress", "in-progress")


def test_task_complete_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p, pl, s = _seed_plan(session)
        task = task_service.create(
            session,
            project_id=p,
            plan_id=pl,
            section_id=s,
            task_id="TSK-001",
            title="t",
            type=TaskType.FEATURE,
            priority=Priority.MEDIUM,
            author="human:test",
        )
        checkout_service.checkout(
            session, task.task_id, agent="agent-X", project_id=sole_project_id(session)
        )
        task_service.complete(
            session, task_id=task.task_id, author="human:test", project_id=sole_project_id(session)
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "task.completed")
        ).scalar_one()
        assert ev.scope_id == "TSK-001"


# --------------------------------------------------------------------------- #
# Document service
# --------------------------------------------------------------------------- #


def _new_doc(session: Session, project_id: ProjectId, doc_key: str) -> int:
    d = doc_service.create(
        session,
        project_id=project_id,
        doc_key=doc_key,
        type=DocumentType.MODULE_SPEC,
        status=DocumentStatus.ACTIVE,
        title="Title",
        author="human:test",
        owner="human:test",
    )
    assert d.row_id is not None
    return d.row_id


def test_doc_create_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        _new_doc(session, p, "doc-1")

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "doc.created")
        ).scalar_one()
        assert ev.scope_id == "doc-1"


def test_doc_patch_section_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        doc_id = _new_doc(session, p, "doc-1")
        doc_service.add_section(
            session,
            project_id=p,
            document_id=doc_id,
            anchor="intro",
            heading="Intro",
            level=1,
            position=0,
            body="hello",
            author="human:test",
        )
        doc_service.patch_section(
            session,
            project_id=p,
            document_id=doc_id,
            anchor="intro",
            new_body="hello world",
            author="human:test",
        )

    with transactional(factory) as session:
        events = list(
            session.execute(
                select(ActivityEventModel).where(ActivityEventModel.kind == "doc.section_updated")
            ).scalars()
        )
        assert len(events) == 1
        assert events[0].scope_id == "doc-1#intro"


def test_doc_delete_section_emits_event(engine_with_schema) -> None:
    """ADO-213: the section delete-path is a write-path like any other."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        doc_id = _new_doc(session, p, "doc-1")
        doc_service.add_section(
            session,
            project_id=p,
            document_id=doc_id,
            anchor="intro",
            heading="Intro",
            level=2,
            position=0,
            body="hello",
            author="human:test",
        )
        doc_service.delete_section(
            session,
            project_id=p,
            document_id=doc_id,
            anchor="intro",
            author="agent:run-X",
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "doc.section_deleted")
        ).scalar_one()
        assert ev.scope_id == "doc-1#intro"
        assert ev.actor_kind == "agent"


def test_doc_delete_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        _new_doc(session, p, "doc-del")

    with transactional(factory) as session:
        doc_service.delete(session, project_id=p, doc_key="doc-del", author="cli")

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "doc.deleted")
        ).scalar_one()
        assert ev.scope_id == "doc-del"


# --------------------------------------------------------------------------- #
# ADR / approval / task-doc / story / comment / checkout / commit / link / repo
# --------------------------------------------------------------------------- #


def test_adr_create_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        adr_service.create(session, project_id=p, title="X", author="human:test")

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "adr.created")
        ).scalar_one()
        assert ev.scope_id == "ADR-001"


def test_question_create_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        question_service.create(
            session, project_id=p, title="X", question="Y?", author="human:test"
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "question.created")
        ).scalar_one()
        assert ev.scope_id == "Q-001"
        assert ev.actor_kind == "human"


def test_approval_request_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        approval_service.request(
            session,
            p,
            approval_type="manual",
            requested_by="orchestrator-run-X",
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "approval.requested")
        ).scalar_one()
        assert ev.actor_kind == "orchestrator"


def test_task_doc_put_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p, pl, s = _seed_plan(session)
        task_row = _make_task(session, p, pl, s, "TD-001")
        task_doc_service.put(
            session,
            project_id=p,
            task_row_id=task_row,
            key="plan",
            title="Plan",
            body="step 1",
            author="human:test",
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "task_doc.created")
        ).scalar_one()
        assert ev.scope_id == f"{task_row}:plan"


def test_story_create_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        story_crud.create(
            session,
            project_id=p,
            story_id="US-001",
            acted_by=role(session, p, "X"),
            narrative="As X, I want Y.",
            priority=Priority.MEDIUM,
            author="human:test",
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "story.created")
        ).scalar_one()
        assert ev.scope_id == "US-001"


def test_story_link_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p, pl, s = _seed_plan(session)
        _make_task(session, p, pl, s, "ST-001")
        story_crud.create(
            session,
            project_id=p,
            story_id="US-001",
            acted_by=role(session, p, "X"),
            narrative="As X, I want Y.",
            priority=Priority.MEDIUM,
            author="human:test",
        )
        story_links.link(
            session,
            project_id=p,
            story_id="US-001",
            to_kind=StoryLinkKind.TASK,
            to_ref="ST-001",
            relation=StoryRelation.IMPLEMENTED_BY,
            author="human:test",
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "story.linked")
        ).scalar_one()
        assert ev.payload["to_ref"] == "ST-001"


def test_comment_create_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        doc_id = _new_doc(session, p, "doc-1")
        comment_service.create(
            session,
            project_id=p,
            document_id=doc_id,
            body="Please fix this.",
            author="human:test",
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "comment.created")
        ).scalar_one()
        assert ev.actor_kind == "human"


def test_checkout_emits_event(engine_with_schema) -> None:
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p, pl, s = _seed_plan(session)
        task = task_service.create(
            session,
            project_id=p,
            plan_id=pl,
            section_id=s,
            task_id="CO-001",
            title="t",
            type=TaskType.FEATURE,
            priority=Priority.MEDIUM,
            author="human:test",
        )
        checkout_service.checkout(
            session, task.task_id, agent="agent-X", project_id=sole_project_id(session)
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "task.checked_out")
        ).scalar_one()
        assert ev.actor_kind == "agent"


def test_commit_link_import_emits_event(engine_with_schema, tmp_path: Path) -> None:
    repo = tmp_path / "demo-repo"
    repo.mkdir()

    def _git(*args: str) -> None:
        __import__("subprocess").run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True
        )

    _git("init", "-q", "--initial-branch=main")
    _git("config", "user.email", "t@example.com")
    _git("config", "user.name", "Tester")
    _git("config", "commit.gpgsign", "false")
    (repo / "x.txt").write_text("x")
    _git("add", "-A")
    _git("commit", "-q", "-m", "feat(CLM-001): initial")

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p, pl, s = _seed_plan(session)
        task_service.create(
            session,
            project_id=p,
            plan_id=pl,
            section_id=s,
            task_id="CLM-001",
            title="t",
            type=TaskType.FEATURE,
            priority=Priority.MEDIUM,
            author="human:test",
        )

    with transactional(factory) as session:
        commit_link_service.import_from_git_log(session, project_id=p, repo_path=repo)

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "commit_link.imported")
        ).scalar_one()
        assert ev.payload["linked"] == 1


def test_link_recalculation_emits_no_events(engine_with_schema) -> None:
    """DEBT-071: ``link`` выводится из тел секций — пересчёт журнал не пишет."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        doc_id = _new_doc(session, p, "doc-1")
        sec = doc_service.add_section(
            session,
            project_id=p,
            document_id=doc_id,
            anchor="intro",
            heading="Intro",
            level=1,
            position=0,
            body="See [[doc:doc-1]].",
            author="human:test",
        )
        (link,) = link_resolver.sync_section(session, saved_row_id(sec))
        link_resolver.resolve_section(session, saved_row_id(sec))
        assert link_resolver.resolve(session, saved_row_id(link)).resolved
        assert link_resolver.verify_section(session, saved_row_id(sec)).ok == 1
        kinds = session.execute(select(ActivityEventModel.kind)).scalars().all()

    assert "doc.section_added" in kinds
    assert not [k for k in kinds if k.startswith("link.")]


def test_repair_emits_event(engine_with_schema, tmp_path: Path) -> None:
    """ADO-192: одно сводное `project.repaired` на прогон — даже на пустом проекте.

    Точечные `doc.imported` / `task.released` эмитят вызываемые сервисы сами,
    поэтому чинить тут нечего: гейт смотрит на след самого write-пути.
    """
    root = tmp_path / "repo"
    root.mkdir()

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session, slug="rep")
        # `_seed_project` минует `project init`, а дерево без него не засеяно —
        # его засеял бы сам repair (ADO-224), и чинить стало бы что.
        doc_tree_service.init_tree(session, project_id=p, author="system:init")
        repair_service.apply(
            session,
            project_id=p,
            root_path=root,
            master_path=root / "MASTER.md",
            slug="rep",
            author="cli:update",
        )

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "project.repaired")
        ).scalar_one()
        assert ev.scope_id == "rep"
        assert ev.payload["applied"] == 0


def test_repo_index_scan_emits_event(engine_with_schema, tmp_path: Path) -> None:
    repo = tmp_path / "demo-repo"
    repo.mkdir()
    (repo / "a.py").write_text("def alpha(): pass\n")

    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        repo_index_service.scan_project(session, project_id=p, repo_path=repo)

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "repo_index.scanned")
        ).scalar_one()
        assert as_json(ev.payload)["files"] >= 1


def test_doc_export_emits_event_only_on_a_real_write(engine_with_schema, tmp_path: Path) -> None:
    """ACU-002: запись файла проекции — мутация, её автор виден в журнале.

    Повторная выгрузка без изменений ничего не пишет на диск — и события нет.
    """
    from cod_doc.services import projection_service

    root = tmp_path / "repo"
    root.mkdir()
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        doc_id = _new_doc(session, p, "exported-doc")
        first = projection_service.export_document(
            session, doc_id, root_path=root, author="agent:curator"
        )
        again = projection_service.export_document(
            session, doc_id, root_path=root, author="agent:curator"
        )
    assert first.written and not again.written

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "doc.exported")
        ).scalar_one()
        assert ev.scope_id == "exported-doc"
        assert ev.actor_id == "agent:curator"
        assert ev.actor_kind == "agent"
        assert ev.payload["content_hash"] == first.content_hash


def _master_with_wrong_hash(root: Path) -> Path:
    (root / "beta.md").write_text("# Beta\n", encoding="utf-8")
    master = root / "MASTER.md"
    master.write_text(
        "# MASTER\n\n- **Ссылка:** 📁 /beta.md | 🗃️ doc:beta_md | 🔑 sha:0123456789ab\n",
        encoding="utf-8",
    )
    return master


def test_master_hash_update_emits_event(engine_with_schema, tmp_path: Path) -> None:
    """ACU-002: реестр хэшей — файл, но пересчёт его — запись в проект."""
    from cod_doc.services import hash_service

    master = _master_with_wrong_hash(tmp_path)
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        updated, _ = hash_service.update_master_hashes(session, p, master, author="cli:update")
    assert updated >= 1

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == hash_service.EVENT_KIND)
        ).scalar_one()
        assert ev.actor_id == "cli:update"
        assert ev.payload["updated"] == updated


def test_master_hash_update_without_changes_emits_nothing(
    engine_with_schema, tmp_path: Path
) -> None:
    from cod_doc.services import hash_service

    master = _master_with_wrong_hash(tmp_path)
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        hash_service.update_master_hashes(session, p, master, author="cli")
        updated, _ = hash_service.update_master_hashes(session, p, master, author="cli")
    assert updated == 0

    with transactional(factory) as session:
        events = (
            session.execute(
                select(ActivityEventModel).where(ActivityEventModel.kind == hash_service.EVENT_KIND)
            )
            .scalars()
            .all()
        )
        assert len(events) == 1


def test_relation_writes_emit_events_atomically(engine_with_schema, tmp_path: Path) -> None:
    """REL-006: relate/unrelate/define_type/deprecate_type оставляют след в той же транзакции."""
    from cod_doc.services import relation_service as rs
    from tests.services.test_relation_service import W

    with make_session_factory(engine_with_schema)() as session:
        w = W(session, tmp_path)
        w.relate("story:US-064", "see_also", "story:US-007")
        rs.unrelate(
            session,
            project_id=w.pid,
            from_ref="story:US-064",
            type="relates_to",
            to_ref="story:US-007",
            author="t",
        )
        spec = rs.RelationTypeSpec("mitigates", "mitigated_by", ["story"], ["adr"])
        rs.define_type(session, project_id=w.pid, spec=spec, author="t")
        rs.deprecate_type(session, project_id=w.pid, name="mitigates", author="t")
        session.flush()
        kinds = set(session.scalars(select(ActivityEventModel.kind)))
    assert {
        "relation.added",
        "relation.removed",
        "relation_type.defined",
        "relation_type.deprecated",
    } <= kinds


def test_persona_writes_emit_events(engine_with_schema, tmp_path: Path) -> None:
    """PER-002: create/update/merge/delete справочника ролей оставляют событие."""
    from cod_doc.services import persona_service as ps
    from tests.services.test_relation_service import W

    with make_session_factory(engine_with_schema)() as session:
        w = W(session, tmp_path)
        for key, title in (("head-chef", "Шеф-повар"), ("chef", "Шеф"), ("cook", "Повар")):
            ps.create(session, project_id=w.pid, key=key, title=title, kind="human", author="t")
        ps.update(session, project_id=w.pid, key="cook", aliases=["Кок"], author="t")
        ps.merge(session, project_id=w.pid, src_key="chef", dst_key="head-chef", author="t")
        ps.delete(session, project_id=w.pid, key="cook", author="t")
        session.flush()
        kinds = set(session.scalars(select(ActivityEventModel.kind)))
    assert {"persona.created", "persona.updated", "persona.merged", "persona.deleted"} <= kinds


def test_release_writes_emit_events(engine_with_schema, tmp_path: Path) -> None:
    """COR-054: запись, правка и удаление релиза оставляют событие."""
    from datetime import UTC, datetime

    from cod_doc.services import release_service as rs
    from tests.services.test_relation_service import W

    at = datetime(2026, 12, 1, tzinfo=UTC)
    with make_session_factory(engine_with_schema)() as session:
        w = W(session, tmp_path)
        for summary in ("a", "b"):
            rs.record(
                session,
                project_id=w.pid,
                version="v1",
                released_at=at,
                summary=summary,
                author="t",
            )
        rs.delete(session, project_id=w.pid, version="v1", author="t")
        session.flush()
        kinds = set(session.scalars(select(ActivityEventModel.kind)))
    assert {"release.recorded", "release.updated", "release.deleted"} <= kinds


def test_milestone_writes_emit_events(engine_with_schema, tmp_path: Path) -> None:
    """COR-040: заведение, правка и удаление вехи оставляют событие."""
    from cod_doc.domain.entities import MilestoneHorizon
    from cod_doc.services import milestone_service as ms
    from tests.services.test_relation_service import W

    with make_session_factory(engine_with_schema)() as session:
        w = W(session, tmp_path)
        ms.create(
            session,
            project_id=w.pid,
            key="m",
            title="t",
            horizon=MilestoneHorizon.NOW,
            author="t",
        )
        ms.update(session, project_id=w.pid, key="m", title="u", author="t")
        ms.delete(session, project_id=w.pid, key="m", author="t")
        session.flush()
        kinds = set(session.scalars(select(ActivityEventModel.kind)))
    assert {"milestone.created", "milestone.updated", "milestone.deleted"} <= kinds


@pytest.mark.parametrize(
    ("author", "kind"),
    [
        ("human:dakh", "human"),
        ("agent:claude-opus-5", "agent"),
        ("routine:graph_health", "routine"),
        ("cli", "cli"),
        ("claude/session-2026-09-08", "unknown"),
    ],
)
def test_authors_of_one_write_path_get_their_own_kind(engine_with_schema, author, kind) -> None:
    """ADO-163: человек, агент и рутина в журнале различимы; неназванный автор — не человек."""
    factory = make_session_factory(engine_with_schema)
    with transactional(factory) as session:
        p = _seed_project(session)
        question_service.create(session, project_id=p, title="X", question="Y?", author=author)

    with transactional(factory) as session:
        ev = session.execute(
            select(ActivityEventModel).where(ActivityEventModel.kind == "question.created")
        ).scalar_one()
        assert (ev.actor_id, ev.actor_kind) == (author, kind)
