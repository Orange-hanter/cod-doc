"""``cod-doc ask gaps`` на линзах раздела F (ASI-065, ASI-066): JSON разбирается."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from cod_doc.config import Config
from cod_doc.domain.entities import (
    DocumentStatus,
    DocumentType,
    Priority,
    TaskType,
    UserStoryStatus,
)
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import adr_service, doc_service, plan_service, story_service, task_service
from tests._ask_cli import ANSWER, READY, ask, script
from tests._roles import role

ALICE = "human:alice"

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


def _seed(fill: Callable[[Session, ProjectId], None]) -> None:
    entry = Config.load().get_project("demo")
    assert entry is not None
    factory, engine = db_for_entry(entry)
    with transactional(factory) as s:
        project = ProjectRepository(s).get_by_slug("demo")
        assert project is not None and project.row_id is not None
        fill(s, project.row_id)
    engine.dispose()


def _guide(s: Session, pid: ProjectId) -> None:
    doc = doc_service.create(
        s, project_id=pid, doc_key="guide", title="Guide", type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE, author="human:alice", owner="human:alice", reindex=False,
    )  # fmt: skip
    assert doc.row_id is not None
    doc_service.add_section(
        s, project_id=pid, document_id=doc.row_id, anchor="setup", heading="Setup", level=2,
        position=0, body="Коротко.", author="human:alice", reindex=False,
    )  # fmt: skip


def test_gaps_for_section(demo: None) -> None:
    _seed(_guide)
    res = ask("gaps", "section:guide#setup", "-p", "demo", "--json")
    assert res.exit_code == 0, res.output
    card = json.loads(res.stdout)
    assert card["target"] == {"kind": "section", "ref": "guide#setup"}
    assert card["lens"] == "section"
    assert {g["rule"] for g in card["gaps"]} == {"section.too_short", "section.no_outgoing_links"}


def _task(s: Session, pid: ProjectId) -> None:
    plan = plan_service.create_plan(s, project_id=pid, scope="pl", principle=None, author=ALICE)
    sec = plan_service.create_section(
        s, project_id=pid, plan_scope="pl", letter="A", title="A", author=ALICE
    )
    assert plan.row_id is not None and sec.row_id is not None
    task_service.create(
        s, project_id=pid, plan_id=plan.row_id, section_id=sec.row_id, task_id="TSK-001",
        title="Задача", type=TaskType.FEATURE, priority=Priority.MEDIUM, author=ALICE,
    )  # fmt: skip


def test_gaps_for_task(demo: None) -> None:
    _seed(_task)
    res = ask("gaps", "task:TSK-001", "-p", "demo", "--json")
    assert res.exit_code == 0, res.output
    card = json.loads(res.stdout)
    assert (card["target"], card["lens"]) == ({"kind": "task", "ref": "TSK-001"}, "task")
    assert [g["rule"] for g in card["gaps"]] == ["task.no_acceptance"]


def _story(s: Session, pid: ProjectId) -> None:
    story_service.create(
        s, project_id=pid, story_id="US-001", acted_by=role(s, pid, "p"), narrative="n", priority=Priority.LOW,
        author=ALICE, status=UserStoryStatus.READY,
    )  # fmt: skip


def test_gaps_for_story(demo: None) -> None:
    _seed(_story)
    res = ask("gaps", "story:US-001", "-p", "demo", "--json")
    assert res.exit_code == 0, res.output
    card = json.loads(res.stdout)
    assert (card["target"], card["lens"]) == ({"kind": "story", "ref": "US-001"}, "story")
    assert [g["rule"] for g in card["gaps"]] == ["story.no_criteria", "story.coverage_incomplete"]


def _adr(s: Session, pid: ProjectId) -> None:
    adr_service.create(s, project_id=pid, adr_id="ADR-001", title="БД", author=ALICE)


def test_gaps_for_adr(demo: None) -> None:
    _seed(_adr)
    res = ask("gaps", "adr:ADR-001", "-p", "demo", "--json")
    assert res.exit_code == 0, res.output
    card = json.loads(res.stdout)
    assert (card["target"], card["lens"]) == ({"kind": "adr", "ref": "ADR-001"}, "adr")
    assert [g["rule"] for g in card["gaps"]] == [
        "adr.few_alternatives", "adr.no_consequences", "adr.no_revisit_criteria",
    ]  # fmt: skip


def test_gaps_for_curator_item(demo: None) -> None:
    """Пункт очереди: документ guide есть в БД, файла на диске нет — дрейф ``missing``."""
    _seed(_guide)
    res = ask("gaps", "curator_item:drift:guide", "-p", "demo", "--json")
    assert res.exit_code == 0, res.output
    card = json.loads(res.stdout)
    assert card["target"] == {"kind": "curator_item", "ref": "drift:guide"}
    assert (card["lens"], card["gaps"]) == ("curator_item", [])
    gone = ask("gaps", "curator_item:drift:nope", "-p", "demo", "--json")
    assert gone.exit_code != 0
    assert "пункт очереди закрыт" in gone.output


def _draft(s: Session, pid: ProjectId) -> None:
    doc = doc_service.create(
        s, project_id=pid, doc_key="draft", title="Draft", type=DocumentType.JOURNAL,
        status=DocumentStatus.DRAFT, author=ALICE, owner=ALICE, reindex=False,
    )  # fmt: skip
    assert doc.row_id is not None
    doc_service.add_section(
        s, project_id=pid, document_id=doc.row_id, anchor="empty", heading="Empty", level=2,
        position=0, body="", author=ALICE, reindex=False,
    )  # fmt: skip


def test_check_mode_prints_remarks(demo: None) -> None:
    """ASI-078: на уровне read (политики нет) check отдаёт детерминированные замечания."""
    _seed(_draft)
    res = ask(
        "document:draft", "проверь", "--mode", "check", "--json", "-p", "demo",
        adapter=script(READY, ANSWER),
    )  # fmt: skip
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["proposals"] == []
    (remark,) = data["remarks"]
    assert (remark["rule"], remark["severity"], remark["ref"]) == (
        "document.draft_not_ready", "warn", "document:draft",
    )  # fmt: skip


def test_project_lens_from_cli(demo: None) -> None:
    """ASI-076: предмет project без ref — глобальный вход."""
    res = ask("project:", "что в проекте?", "-p", "demo", "--json", adapter=script(READY, ANSWER))
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["stopped"] == "answered"
