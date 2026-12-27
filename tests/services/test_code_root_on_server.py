"""DEBT-094, DEBT-095: на сервере ``project.root_path`` — путь другой машины, копия лежит по реестру."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from cod_doc.config import Config, ProjectEntry
from cod_doc.domain.entities import DocumentStatus, DocumentType, QuestionLinkKind
from cod_doc.infra.db import make_session_factory, transactional
from cod_doc.infra.models import DocumentModel, LinkModel, ProjectModel
from cod_doc.services import (
    context_service,
    doc_service,
    import_service,
    link_service,
    llm_privacy,
    project_root,
    question_service,
)
from cod_doc.services.assist_service import TargetRef, lens_context
from cod_doc.services.assist_service.gaps import is_drifted
from cod_doc.services.assist_service.lenses import resolve_target
from cod_doc.services.assist_service.privacy import policy_for

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.engine import Engine
    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

AUTHOR = "tester"


@pytest.fixture
def server(engine_with_schema: Engine, tmp_path: Path) -> Iterator[tuple[Session, ProjectId, Path]]:
    root = tmp_path / "projects" / "p"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\ndef f():\n    pass\n", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("наружу\n", encoding="utf-8")
    Config.load().add_project(ProjectEntry(name="p", path=str(root)))
    with transactional(make_session_factory(engine_with_schema)) as session:
        project = ProjectModel(slug="p", title="p", root_path=str(tmp_path / "mac" / "p"))
        session.add(project)
        session.flush()
        yield session, project.row_id, root


def test_question_code_link_resolves_and_shows_code(
    server: tuple[Session, ProjectId, Path],
) -> None:
    session, pid, _root = server
    assert question_service.check_edge(session, pid, QuestionLinkKind.CODE, "src/a.py#f") == (
        True,
        None,
    )
    excerpt = question_service.code_excerpt(session, pid, "src/a.py#f")
    assert excerpt is not None
    assert "def f():" in [line["text"] for line in excerpt["lines"]]
    ok, reason = question_service.check_edge(session, pid, QuestionLinkKind.CODE, "src/gone.py")
    assert ok is False
    assert reason is not None and "file not found" in reason


@pytest.mark.parametrize(
    "ref", ["../../outside.txt", "src/../../../outside.txt", "src/link.txt", "pkg.py"]
)
def test_code_ref_never_leaves_project(server: tuple[Session, ProjectId, Path], ref: str) -> None:
    """Корень на сервере стал настоящим: ``..`` и симлинк показали бы чужой файл."""
    session, pid, root = server
    (root / "src" / "link.txt").symlink_to(root.parent.parent / "outside.txt")
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").symlink_to(root.parent.parent / "outside.txt")
    assert ref == "pkg.py" or (root / ref).is_file()
    assert link_service.resolve_code_ref(session, pid, ref, None)[0] is False
    assert question_service.code_excerpt(session, pid, ref) is None


@pytest.mark.parametrize(
    "ref", [".git/config", ".cod-doc/x", "app/.env.local", "src/alias", ".GIT/config"]
)
def test_service_files_are_not_found(server: tuple[Session, ProjectId, Path], ref: str) -> None:
    """Ни фрагмента, ни подсказки: ``.env#кусок`` угадывал бы секрет по ответу проверки."""
    session, pid, root = server
    for name in (".git/config", ".GIT/config", ".cod-doc/x", "app/.env.local", "app/.env.example"):
        (root / name).parent.mkdir(exist_ok=True)
        (root / name).write_text("token\n", encoding="utf-8")
    (root / "src" / "alias").symlink_to(root / ".git" / "config")
    assert (root / ref).is_file()
    assert question_service.code_excerpt(session, pid, ref) is None
    answers = {
        link_service.resolve_code_ref(session, pid, ref, sym) for sym in ("token", "нет", None)
    }
    assert len(answers) == 1
    assert next(iter(answers))[0] is False
    assert link_service.resolve_code_ref(session, pid, "app/.env.example", "token")[0]


def test_ignore_file_is_read_from_the_same_root(server: tuple[Session, ProjectId, Path]) -> None:
    session, pid, root = server
    (root / ".cod-doc").mkdir()
    (root / llm_privacy.IGNORE_FILE).write_text("src/a.py\n", encoding="utf-8")
    policy = policy_for(session, pid, Config.load())
    assert llm_privacy.is_ignored(policy, "code:src/a.py")
    assert not llm_privacy.is_ignored(policy, "code:src/b.py")


def test_root_is_unknown_without_registry_and_path(server: tuple[Session, ProjectId, Path]) -> None:
    """Пустой ``root_path`` не превращается в текущий каталог процесса."""
    session, pid, root = server
    session.get_one(ProjectModel, pid).root_path = ""
    assert project_root.of(session, pid) == root
    Config.load().remove_project("p")
    assert project_root.of(session, pid) is None
    assert link_service.resolve_code_ref(session, pid, "src/a.py", None)[0] is False


def test_master_and_drift_are_read_from_the_same_root(
    server: tuple[Session, ProjectId, Path],
) -> None:
    """DEBT-095: MASTER.md ассистенту, ``master_stale`` и пробел «расходится с БД»."""
    session, pid, root = server
    text = "---\ntitle: M\ntype: guide\nstatus: draft\n---\n# M\n\n## Обзор\n\nКорпус.\n"
    report = import_service.import_or_update_markdown(
        session,
        project_id=pid,
        doc_key="master",
        raw_markdown=text,
        author=AUTHOR,
        source_sha256=hashlib.sha256(text.encode()).hexdigest(),
        path="MASTER.md",
    )
    doc = session.get_one(DocumentModel, report.document.row_id)
    (root / "MASTER.md").write_text(text, encoding="utf-8")

    def master_stale() -> object:
        packet = context_service.context_get(
            session, pid, "document", "master", depth="L0", master_content=text
        )
        return packet["core"]["master_stale"]

    def master_title(*ignore: str) -> str | None:
        target = TargetRef("project", "", screen="tasks_list")
        lens, info = resolve_target(session, pid, target)
        packet = lens_context.build(
            session,
            pid,
            lens,
            info,
            target,
            chips=(),
            policy=llm_privacy.load_policy(root, extra_ignore=ignore),
            budget=lens_context.ContextBudget(50_000),
        )
        return next((i.title for i in packet.items if i.ref == "code:MASTER.md"), None)

    assert (master_stale(), is_drifted(session, doc)) == (False, False)
    assert master_title() == "MASTER (L0)"
    assert master_title("MASTER.md") is None
    (root / "MASTER.md").write_text(text + "\nПравка на диске.\n", encoding="utf-8")
    assert (master_stale(), is_drifted(session, doc)) == (True, True)
    assert master_title() == "MASTER (L0) — расходится с БД"
    for secret in (".env", ".git/config"):
        (root / secret).parent.mkdir(exist_ok=True)
        (root / secret).write_text("TOKEN=1\n", encoding="utf-8")
        (root / "MASTER.md").unlink()
        (root / "MASTER.md").symlink_to(root / secret)
        assert master_title() is None


def test_section_links_do_not_judge_by_stale_copy(server: tuple[Session, ProjectId, Path]) -> None:
    """Копия на сервере отстаёт: ссылка секции на новый файл — не находка."""
    session, pid, root = server
    (root / ".git").mkdir()
    doc = doc_service.create(
        session,
        project_id=pid,
        doc_key="d/one",
        title="D",
        type=DocumentType.MODULE_SPEC,
        status=DocumentStatus.ACTIVE,
        author=AUTHOR,
        path="d/one.md",
        owner=AUTHOR,
    )
    assert doc.row_id is not None
    section = doc_service.add_section(
        session,
        project_id=pid,
        document_id=doc.row_id,
        anchor="a",
        heading="A",
        level=2,
        position=0,
        body="См. [новый](src/new.py).",
        author=AUTHOR,
    )
    assert section.row_id is not None
    link_service.verify_section(session, section.row_id)
    link = session.scalars(select(LinkModel)).one()
    assert (link.kind, link.resolved) == ("code", True)
