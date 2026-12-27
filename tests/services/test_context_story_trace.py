"""COR-005, COR-006, COR-053 (RFC 43 §3.3, §9): L2 истории — след, видение, тексты задач."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from click.testing import CliRunner

from cod_doc.cli import main
from cod_doc.config import Config, ProjectEntry
from cod_doc.domain.entities import (
    ADRStatus,
    DocumentStatus,
    DocumentType,
    Priority,
    TaskStatus,
    UserStoryStatus,
)
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import (
    CommitLinkModel,
    DependencyModel,
    PlanModel,
    PlanSectionModel,
    ProjectModel,
    TaskModel,
)
from cod_doc.mcp.server import mcp
from cod_doc.services import (
    adr_service,
    context_service,
    doc_service,
    relation_service,
    story_service,
    story_trace,
    task_doc_service,
)
from tests._alembic import run_alembic
from tests._json import as_json
from tests._roles import role

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId


AUTHOR = "human:test"
SHA_A = "a" * 40
SHA_B = "b" * 40
DAY = [datetime(2026, 12, d, tzinfo=UTC) for d in range(1, 29)]
SLUG = "p"


@pytest.fixture
def project(tmp_path: Path) -> Iterator[Any]:
    """Фабрика сессий проекта ``p``: история US-001 с тремя задачами, TS-900 — чужая."""
    root = tmp_path / SLUG
    (root / ".cod-doc").mkdir(parents=True)
    (root / "MASTER.md").write_text("# Master\n\nОбзор [важный].\n", encoding="utf-8")
    url = f"sqlite:///{root / '.cod-doc' / 'state.db'}"
    run_alembic("upgrade", "head", db_url=url)
    cfg = Config.load()
    cfg.add_project(ProjectEntry(name=SLUG, path=str(root)))
    engine = make_engine(url)
    factory = make_session_factory(engine)
    with transactional(factory) as session:
        now = datetime.now(UTC)
        proj = ProjectModel(slug=SLUG, title="P", root_path=str(root), config_json={})
        session.add(proj)
        session.flush()
        pid = proj.row_id
        plan = PlanModel(project_id=pid, scope="p-plan", created=now, last_updated=now)
        session.add(plan)
        session.flush()
        sec = PlanSectionModel(
            plan_id=plan.row_id, letter="A", title="Core", slug="A-Core", position=0
        )
        session.add(sec)
        session.flush()
        for task_id in ("TS-001", "TS-002", "TS-003", "TS-900"):
            session.add(
                TaskModel(
                    project_id=pid,
                    task_id=task_id,
                    plan_id=plan.row_id,
                    section_id=sec.row_id,
                    title=f"Task {task_id}",
                    status="done",
                    type="feature",
                    priority="medium",
                )
            )
        session.flush()
        story_service.create(
            session,
            project_id=pid,
            story_id="US-001",
            acted_by=role(session, pid, "user"),
            narrative="As a user",
            priority=Priority.MEDIUM,
            status=UserStoryStatus.DRAFT,
            author=AUTHOR,
        )
        for task_id in ("TS-001", "TS-002", "TS-003"):
            _relate(session, pid, "story:US-001", "implemented_by", f"task:{task_id}")
    yield factory
    engine.dispose()


@pytest.fixture
def seeded(project: Any) -> Iterator[tuple[Session, ProjectId]]:
    with transactional(project) as session:
        yield session, _pid(session)


def _pid(session: Session) -> ProjectId:
    return session.query(ProjectModel).one().row_id


def _relate(session: Session, pid: ProjectId, frm: str, type_: str, to: str) -> None:
    relation_service.relate(
        session, project_id=pid, from_ref=frm, type=type_, to_ref=to, author=AUTHOR
    )


def _adr(session: Session, pid: ProjectId, adr_id: str, *tasks: str) -> None:
    adr_service.create(session, project_id=pid, title=f"T {adr_id}", adr_id=adr_id, author=AUTHOR)
    for task_id in tasks:
        adr_service.link_task(
            session, project_id=pid, adr_id=adr_id, task_id=task_id, author=AUTHOR
        )


def _link(
    session: Session,
    pid: ProjectId,
    task_id: str,
    sha: str,
    ts: datetime | None,
    message: str = "m",
) -> None:
    session.add(
        CommitLinkModel(
            project_id=pid, task_id=task_id, sha=sha, short_sha=sha[:12], message=message, ts=ts
        )
    )
    session.flush()


def _complete(session: Session, task_id: str, sha: str, at: datetime | None) -> None:
    task = session.query(TaskModel).filter_by(task_id=task_id).one()
    task.completed_commit, task.completed_at = sha, at
    session.flush()


def _story(session: Session, pid: ProjectId, depth: str = "L2", **kw: Any) -> dict[str, Any]:
    return as_json(context_service.context_get(session, pid, "story", "US-001", depth=depth, **kw))


def test_l2_adds_task_adr_and_both_commits(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _adr(session, pid, "ADR-001", "TS-002")
    _adr(session, pid, "ADR-900", "TS-900")
    _link(session, pid, "TS-001", SHA_A, DAY[0], "feat: первый\n\nтело")
    _link(session, pid, "TS-002", SHA_B, DAY[1], "fix: второй")
    _link(session, pid, "TS-900", "9" * 40, DAY[2])
    out = _story(session, pid)
    assert out["meta"]["effective_depth"] == "L2"
    assert [(a["ref"], a["why"], a["status"]) for a in out["related"]["adrs"]] == [
        ("adr:ADR-001", "adr:via_task:TS-002", ADRStatus.PROPOSED.value)
    ]
    assert [(c["sha"], c["why"], c["title"]) for c in out["related"]["commits"]] == [
        (SHA_B, "commit:TS-002", "fix: второй"),
        (SHA_A, "commit:TS-001", "feat: первый"),
    ]
    l1 = _story(session, pid, "L1")
    assert l1["related"]["adrs"] == []
    assert "commits" not in l1["related"]


def test_adr_linked_through_graph_is_visible_once(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _adr(session, pid, "ADR-001", "TS-003", "TS-002")
    _adr(session, pid, "ADR-002")
    _relate(session, pid, "adr:ADR-002", "implemented_by", "task:TS-001")
    why = {a["adr_id"]: a["why"] for a in _story(session, pid)["related"]["adrs"]}
    assert why == {"ADR-001": "adr:via_task:TS-002", "ADR-002": "adr:via_task:TS-001"}


def test_adr_linked_to_story_itself_is_not_repeated(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _adr(session, pid, "ADR-001", "TS-001")
    _relate(session, pid, "story:US-001", "relates_to", "adr:ADR-001")
    direct = _story(session, pid, "L1")["related"]["adrs"]
    assert [a["ref"] for a in direct] == ["adr:ADR-001"]
    assert _story(session, pid)["related"]["adrs"] == direct


def test_completed_commit_alone_is_enough(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _complete(session, "TS-001", "abc1234", DAY[3])
    assert _story(session, pid)["related"]["commits"] == [
        {
            "sha": "abc1234",
            "title": None,
            "why": "commit:TS-001",
            "task_ids": ["TS-001"],
            "ts": DAY[3].isoformat(),
        }
    ]


@pytest.mark.parametrize("recorded", [SHA_A, SHA_A[:7], SHA_A[:8].upper()])
def test_same_sha_in_both_sources_is_one_entry(
    seeded: tuple[Session, ProjectId], recorded: str
) -> None:
    """``task_complete`` пишут и сокращённым sha: на живой базе таких треть."""
    session, pid = seeded
    _link(session, pid, "TS-001", SHA_A, DAY[0], "feat: один")
    _complete(session, "TS-001", recorded, DAY[5])
    _complete(session, "TS-002", recorded, DAY[6])
    assert _story(session, pid)["related"]["commits"] == [
        {
            "sha": SHA_A,
            "title": "feat: один",
            "why": "commit:TS-001",
            "task_ids": ["TS-001", "TS-002"],
            "ts": DAY[0].isoformat(),
        }
    ]


def test_only_last_commits_go_in_and_total_is_named(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    count = story_trace.MAX_COMMITS + 3
    shas = [f"{n:040x}" for n in range(1, count + 1)]
    for n, sha in enumerate(shas):
        _link(session, pid, "TS-001", sha, DAY[n])
    out = _story(session, pid)
    assert [c["sha"] for c in out["related"]["commits"]] == shas[:2:-1]
    assert out["meta"]["related_total"] == {"commits": count}
    assert out["meta"]["truncated"] is False


def test_task_documents_join_l1_documents(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    task = session.query(TaskModel).filter_by(task_id="TS-002").one()
    task_doc_service.put(
        session,
        task_row_id=task.row_id,
        project_id=pid,
        key="plan",
        title="План",
        body="b",
        author=AUTHOR,
    )
    assert _story(session, pid, "L1")["related"]["documents"] == []
    assert _story(session, pid)["related"]["documents"] == [
        {
            "kind": "task_doc",
            "key": "plan",
            "title": "План",
            "why": "doc:via_task:TS-002",
            "task_id": "TS-002",
        }
    ]


def _vision_doc(session: Session, pid: ProjectId, preamble: str = "") -> None:
    doc = doc_service.create(
        session,
        project_id=pid,
        doc_key="docs/VISION",
        type=DocumentType.GUIDE,
        status=DocumentStatus.ACTIVE,
        title="Видение",
        author=AUTHOR,
        owner=AUTHOR,
        path="docs/VISION.md",
        preamble=preamble,
        reindex=False,
    )
    assert doc.row_id is not None
    sections = (("empty", " "), ("goal", "Цель [одна]."), ("long", "д" * 700))
    for position, (anchor, body) in enumerate(sections):
        doc_service.add_section(
            session,
            document_id=doc.row_id,
            project_id=pid,
            anchor=anchor,
            heading=f"H {anchor}",
            level=2,
            position=position,
            body=body,
            author=AUTHOR,
        )


def test_vision_sections_come_with_excerpt(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _vision_doc(session, pid)
    for anchor in ("goal", "long"):
        _relate(session, pid, "story:US-001", "derived_from", f"section:docs/VISION#{anchor}")
    vision = _story(session, pid)["related"]["vision"]
    assert vision[0] == {
        "ref": "section:docs/VISION#goal",
        "title": "H goal",
        "why": "vision:derived_from",
        "resolved": True,
        "doc_key": "docs/VISION",
        "anchor": "goal",
        "excerpt": "Цель [одна].",
    }
    assert vision[1]["excerpt"] == "д" * 600 + "…"
    l1 = _story(session, pid, "L1")["related"]
    assert "vision" not in l1
    assert [d["why"] for d in l1["documents"]] == ["derived_from", "derived_from"]


@pytest.mark.parametrize(
    ("preamble", "expected"), [("", "Цель [одна]."), ("Вступление", "Вступление")]
)
def test_vision_document_gives_its_opening(
    seeded: tuple[Session, ProjectId], preamble: str, expected: str
) -> None:
    session, pid = seeded
    _vision_doc(session, pid, preamble)
    _relate(session, pid, "document:docs/VISION", "derives", "story:US-001")
    (card,) = _story(session, pid)["related"]["vision"]
    assert (card["ref"], card["anchor"]) == ("document:docs/VISION", None)
    assert card["excerpt"] == expected


def test_derived_from_task_is_refused_with_allowed_kinds(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    with pytest.raises(relation_service.RelationError) as exc:
        _relate(session, pid, "story:US-001", "derived_from", "task:TS-001")
    assert "'derived_from' не определена для story → task" in str(exc.value)
    assert "'derived_from' определена для: story → document, section." in str(exc.value)


def test_l2_that_does_not_fit_is_dropped_whole(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _adr(session, pid, "ADR-001", "TS-001")
    for n in range(story_trace.MAX_COMMITS + 1):
        _link(session, pid, "TS-001", f"{n + 1:040x}", DAY[n], "x" * 60)
    budget = _story(session, pid, "L1")["meta"]["tokens_used"] + 100
    out = _story(session, pid, token_budget=budget)
    assert out["meta"]["effective_depth"] == "L1"
    assert out["meta"]["truncated"] is True
    assert out["meta"]["tokens_used"] <= budget
    assert out["meta"]["related_total"] == {}
    assert out["related"]["adrs"] == []
    assert "commits" not in out["related"]


def _open(session: Session, task_id: str, priority: str, text: str | None, dod: str | None) -> None:
    task = session.query(TaskModel).filter_by(task_id=task_id).one()
    task.status, task.priority, task.description, task.acceptance = (
        TaskStatus.TODO,
        Priority(priority),
        text,
        dod,
    )
    session.flush()


_TEXT_KEYS = ("description", "acceptance", "texts_truncated")


def _texts(out: dict[str, Any]) -> dict[str, tuple[Any, ...]]:
    return {
        t["task_id"]: tuple(t.get(k, "нет ключа") for k in _TEXT_KEYS)
        for t in out["related"]["tasks"]
    }


ABSENT = ("нет ключа",) * 3


def test_l2_gives_texts_of_open_tasks(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _open(session, "TS-001", "high", "Что сделать", "Готово, когда")
    _open(session, "TS-002", "low", "", None)
    session.query(TaskModel).filter_by(task_id="TS-003").one().description = "закрыта"
    session.flush()
    out = _story(session, pid)
    assert _texts(out) == {
        "TS-001": ("Что сделать", "Готово, когда", False),
        "TS-002": (None, None, False),
        "TS-003": ABSENT,
    }
    assert out["meta"]["truncated"] is False
    assert set(_texts(_story(session, pid, "L1")).values()) == {ABSENT}


def test_task_texts_are_cut_before_the_trace(seeded: tuple[Session, ProjectId]) -> None:
    """Бюджет кончился на второй задаче: след и видение целы, третья без текста."""
    session, pid = seeded
    _adr(session, pid, "ADR-001", "TS-001")
    _link(session, pid, "TS-001", SHA_A, DAY[0])
    _vision_doc(session, pid)
    _relate(session, pid, "story:US-001", "derived_from", "section:docs/VISION#goal")
    for task_id, priority in (("TS-001", "critical"), ("TS-002", "high"), ("TS-003", "low")):
        _open(session, task_id, priority, None, None)
    bare = _story(session, pid)["meta"]["tokens_used"]
    for task_id, priority in (("TS-001", "critical"), ("TS-002", "high"), ("TS-003", "low")):
        _open(session, task_id, priority, "о" * 200, "к" * 200)
    out = _story(session, pid, token_budget=bare + 150)
    related, meta = out["related"], out["meta"]
    assert [len(related[slot]) for slot in ("adrs", "commits", "vision")] == [1, 1, 1]
    assert (meta["effective_depth"], meta["truncated"]) == ("L2", True)
    assert meta["tokens_used"] <= bare + 150
    first, second, third = _texts(out).values()
    assert first == ("о" * 200, "к" * 200, False)
    assert second[0].endswith("…")
    assert second[1].endswith("…")
    assert second[2] is True
    assert third == (None, None, True)


def test_task_texts_do_not_come_without_the_trace(seeded: tuple[Session, ProjectId]) -> None:
    session, pid = seeded
    _adr(session, pid, "ADR-001", "TS-001")
    _open(session, "TS-001", "high", "о", "к")
    budget = _story(session, pid, "L1")["meta"]["tokens_used"] + 1
    out = _story(session, pid, token_budget=budget)
    assert (out["meta"]["effective_depth"], out["meta"]["truncated"]) == ("L1", True)
    assert _texts(out)["TS-001"] == ABSENT


def _seed_trace(session: Session) -> None:
    pid = _pid(session)
    _adr(session, pid, "ADR-001", "TS-001")
    _vision_doc(session, pid)
    _relate(session, pid, "story:US-001", "derived_from", "section:docs/VISION#goal")
    _link(session, pid, "TS-001", SHA_A, DAY[0], "fix [wip]: один")
    relation_service.relate(
        session,
        project_id=pid,
        from_ref="story:US-001",
        type="designed_in",
        to_ref="design:ui.pen#n1",
        note="Экран [зала]",
        author=AUTHOR,
    )
    _complete(session, "TS-002", "abc1234", DAY[3])
    _open(session, "TS-003", "high", "Описание [три] " + "о" * 2000, "Критерий")
    rows = {t.task_id: t.row_id for t in session.query(TaskModel)}
    session.add(DependencyModel(from_task_id=rows["TS-003"], to_task_id=rows["TS-900"]))
    session.query(TaskModel).filter_by(task_id="TS-900").one().status = TaskStatus.TODO
    session.flush()


@pytest.mark.parametrize("budget", [8000, 270, 150])
async def test_cli_and_mcp_give_the_same_package(project: Any, budget: int) -> None:
    with transactional(project) as session:
        _seed_trace(session)
    args = {"project": SLUG, "target_kind": "story", "target_id": "US-001"}
    content, structured = as_json(
        await mcp.call_tool("context_get", {**args, "depth": "L2", "token_budget": budget})
    )
    argv = ["ctx", "get", "story", "US-001", "-p", SLUG, "--depth", "L2", "--json"]
    cli = CliRunner().invoke(main, [*argv, "--token-budget", str(budget)])
    assert cli.exit_code == 0, cli.output
    via_cli, via_mcp = json.loads(cli.output), json.loads(content[0].text)
    assert via_mcp == structured
    assert "master_excerpt" in via_cli["core"]
    marks = {8000: False, 270: True, 150: "нет ключа"}  # целиком, урезано, L2 не вошёл
    assert _texts(via_cli)["TS-003"][2] == marks[budget]
    for payload in (via_cli, via_mcp):
        del payload["meta"]["generated_at"]
    assert via_cli == via_mcp


def test_cli_text_names_trace_and_refuses_unknown_target(project: Any) -> None:
    with transactional(project) as session:
        _seed_trace(session)
    runner = CliRunner()
    shown = runner.invoke(main, ["ctx", "get", "story", "US-001", "-p", SLUG, "--depth", "L2"])
    assert shown.exit_code == 0, shown.output
    assert "adr:ADR-001 T ADR-001 — adr:via_task:TS-001" in shown.output
    assert f"{SHA_A} fix [wip]: один — commit:TS-001" in shown.output
    assert "Цель [одна]." in shown.output
    assert "design:ui.pen#n1  — design:designed_in" in shown.output
    assert "note: Экран [зала]" in shown.output
    assert "ждёт: TS-900 (todo)" in shown.output
    assert "description: Описание [три]" in shown.output
    assert "acceptance: Критерий" in shown.output
    assert "тексты урезаны" not in shown.output
    missing = runner.invoke(main, ["ctx", "get", "story", "US-999", "-p", SLUG])
    assert missing.exit_code == 1
    assert "Story not found: 'US-999'" in missing.output
