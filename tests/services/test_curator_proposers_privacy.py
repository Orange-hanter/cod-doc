"""ASI-008: предлагатели куратора не отправляют в модель источники из `llm-ignore`."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from click.testing import CliRunner
from sqlalchemy import text

from cod_doc.cli import main
from cod_doc.config import Config
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.infra.repositories import ProjectRepository
from cod_doc.services import (
    curator_proposers,
    llm_privacy,
    repo_index_service,
)
from tests._json import as_json
from tests.services.test_curator_link_proposer import FakeModel

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy.orm import sessionmaker

_PROJECT = "privprop"
_FM = "---\ntype: standard\nstatus: active\nowner: dakh\n---\n"


@pytest.fixture
def project(tmp_path: Path, isolated_cod_doc_home: Path) -> Iterator[sessionmaker]:
    root = tmp_path / _PROJECT
    (root / "guides").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "guides" / "install-guide.md").write_text(
        f"{_FM}# Install guide\n\nКак поставить.\n", encoding="utf-8"
    )
    (root / "alpha.md").write_text(
        f"{_FM}# Alpha\n\n## Setup\n\nСм. [гайд](install-guide.md).\n", encoding="utf-8"
    )
    runner = CliRunner()
    assert runner.invoke(main, ["project", "add", str(root), "--name", _PROJECT]).exit_code == 0
    assert runner.invoke(main, ["import", "docs", _PROJECT]).exit_code == 0
    entry = Config.load().get_project(_PROJECT)
    assert entry is not None
    factory, engine = db_for_entry(entry)
    with transactional(factory) as session:
        row = ProjectRepository(session).get_by_slug(_PROJECT)
        assert row is not None and row.row_id is not None
        repo_index_service.scan_project(session, project_id=row.row_id, repo_path=root)
    try:
        yield factory
    finally:
        engine.dispose()


def _run(
    factory: sessionmaker, model: FakeModel, ignore: tuple[str, ...] | None
) -> curator_proposers.ProposerStats:
    stats = curator_proposers.ProposerStats()
    policy = None if ignore is None else llm_privacy.load_policy(None, extra_ignore=ignore)
    with transactional(factory) as session:
        row = ProjectRepository(session).get_by_slug(_PROJECT)
        assert row is not None and row.row_id is not None
        curator_proposers.propose_link_retargets(
            session,
            row.row_id,
            chooser=model,
            max_proposals=10,
            author="agent:curator",
            stats=stats,
            policy=policy,
        )
    return stats


def test_ignored_doc_is_not_sent(project) -> None:
    model = FakeModel()

    stats = _run(project, model, ("doc:alpha",))

    assert model.prompts == []
    assert stats.reported == [{"kind": "link", "ref": "alpha#setup", "reason": "llm-ignore"}]


def test_ignored_candidate_is_not_offered(project) -> None:
    model = FakeModel()

    stats = _run(project, model, ("doc:*install-guide*", "doc:**/*install-guide*"))

    assert model.prompts == []
    assert stats.reported == [{"kind": "link", "ref": "alpha#setup", "reason": "нет кандидатов"}]


def test_without_policy_everything_goes_to_the_model(project) -> None:
    model = FakeModel()

    _run(project, model, None)

    assert len(model.prompts) == 1


def test_closed_candidates_do_not_crowd_out_open_ones() -> None:
    """Ревью #322: отсев llm-ignore идёт до обрезки до MAX_CANDIDATES."""
    from cod_doc.services import curator_proposers as cp

    policy = llm_privacy.load_policy(None, extra_ignore=["secret/**"])
    closed = [f"secret/f{i}.py" for i in range(cp.MAX_CANDIDATES)]
    opened = [f"src/f{i}.py" for i in range(cp.MAX_CANDIDATES)]
    got = cp._open_code(policy, closed + opened)
    assert got == opened[: cp.MAX_CANDIDATES]


def _relabel(factory: sessionmaker, doc_key: str, label: str) -> None:
    # Мимо ORM: метка, которой эта версия не знает, приходит только так.
    with transactional(factory) as session:
        done = session.execute(
            text("UPDATE document SET sensitivity = :s WHERE doc_key = :k"),
            {"s": label, "k": doc_key},
        )
        assert as_json(done).rowcount == 1


@pytest.mark.parametrize("label", ["restricted", "top-secret"])
@pytest.mark.parametrize("ignore", [None, ()])
def test_restricted_doc_is_not_sent(project, label, ignore) -> None:
    """DEBT-093: метка закрывает текст секции и без правил llm-ignore."""
    _relabel(project, "alpha", label)
    model = FakeModel()

    stats = _run(project, model, ignore)

    assert model.prompts == []
    assert stats.reported == [{"kind": "link", "ref": "alpha#setup", "reason": "restricted"}]


@pytest.mark.parametrize("label", ["restricted", "top-secret"])
def test_restricted_candidate_is_not_offered(project, label) -> None:
    _relabel(project, "guides/install-guide", label)
    model = FakeModel()

    stats = _run(project, model, None)

    assert model.prompts == []
    assert stats.reported == [{"kind": "link", "ref": "alpha#setup", "reason": "нет кандидатов"}]


@pytest.mark.parametrize("ignore", [None, ()])
def test_secret_on_the_cut_does_not_reach_the_prompt(project, ignore) -> None:
    """DEBT-101: секция обрезается после маски, начало секрета не остаётся."""
    wall = f"{'AKIA' + 'Q' * 16} " * 200
    with transactional(project) as session:
        done = session.execute(
            text("UPDATE section SET body = body || :w WHERE anchor = 'setup'"), {"w": f" {wall}"}
        )
        assert as_json(done).rowcount == 1
    model = FakeModel()

    _run(project, model, ignore)

    (prompt,) = model.prompts
    assert "[masked:" in prompt
    assert "AKIA" not in prompt


@pytest.mark.parametrize("rule", ["alpha.md", "real/"])
def test_doc_closed_by_its_file_is_not_sent(project, rule) -> None:
    """DEBT-106: правило на путь файла и на конец символьной ссылки закрывает текст из базы."""
    entry = Config.load().get_project(_PROJECT)
    assert entry is not None
    if rule == "real/":
        (entry.root / "real").mkdir()
        (entry.root / "alpha.md").rename(entry.root / "real" / "a.md")
        (entry.root / "alpha.md").symlink_to(entry.root / "real" / "a.md")
        _run(project, before := FakeModel(), ())
        assert len(before.prompts) == 1
    model = FakeModel()

    stats = _run(project, model, (rule,))

    assert model.prompts == []
    assert stats.reported == [{"kind": "link", "ref": "alpha#setup", "reason": "llm-ignore"}]


def test_candidate_closed_by_its_file_is_not_offered(project) -> None:
    model = FakeModel()

    stats = _run(project, model, ("guides/",))

    assert model.prompts == []
    assert stats.reported == [{"kind": "link", "ref": "alpha#setup", "reason": "нет кандидатов"}]
