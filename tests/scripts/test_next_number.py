"""`scripts/next_number.py` видит номера там, где их не видит своя папка.

Инцидент: незакоммиченный `proposals/38-diagram-renderer-pele.md` в основной
копии и влитый в main `38-delivery-cycles.md` получили один номер, потому что
каждый автор смотрел только в своё дерево. Тест строит одноразовый репозиторий
с теми же источниками номеров — чужая ветка, ветка remote, неотслеженный файл
в соседнем worktree, строка README без файла — и проверяет, что следующий номер
больше каждого из них.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "next_number.py"


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=_env(), check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit_file(repo: Path, rel: str, text: str = "x\n") -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    _git("add", rel, cwd=repo)
    _git("commit", "-q", "-m", f"add {rel}", cwd=repo)


def _init(path: Path) -> Path:
    _git("init", "-q", "--initial-branch=main", str(path), cwd=path.parent)
    for key, value in (
        ("user.email", "t@example.com"),
        ("user.name", "t"),
        ("commit.gpgsign", "false"),
    ):
        _git("config", key, value, cwd=path)
    return path


def _run(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "proposals", "--no-fetch", *args],
        cwd=cwd,
        env=_env(),
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """main: 01; ветка remote: 07; локальная ветка: 03; соседний worktree: 05 без коммита."""
    origin = _init(tmp_path / "origin")
    _commit_file(origin, "proposals/01-first.md")
    _git("checkout", "-q", "-b", "pr-branch", cwd=origin)
    _commit_file(origin, "proposals/07-open-pr.md")
    _git("checkout", "-q", "main", cwd=origin)

    _git("clone", "-q", str(origin), str(tmp_path / "work"), cwd=tmp_path)
    work = tmp_path / "work"
    for key, value in (
        ("user.email", "t@example.com"),
        ("user.name", "t"),
        ("commit.gpgsign", "false"),
    ):
        _git("config", key, value, cwd=work)
    _git("checkout", "-q", "-b", "local-branch", cwd=work)
    _commit_file(work, "proposals/03-local.md")
    _git("checkout", "-q", "main", cwd=work)

    sibling = tmp_path / "sibling"
    _git("worktree", "add", "-q", "-b", "sibling", str(sibling), cwd=work)
    (sibling / "proposals" / "05-untracked.md").write_text("draft\n", encoding="utf-8")
    return work


def test_next_number_is_above_every_source(repo: Path) -> None:
    result = _run(repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "08", result.stderr
    assert "pr-branch" in result.stderr  # максимум пришёл из ветки remote


def test_untracked_file_in_sibling_worktree_counts(repo: Path, tmp_path: Path) -> None:
    (tmp_path / "sibling" / "proposals" / "12-big-draft.md").write_text("x\n", encoding="utf-8")
    assert _run(repo).stdout.strip() == "13"


def test_readme_row_without_file_keeps_its_number(repo: Path) -> None:
    """Номер не переиспользуется: отклонённый RFC остаётся строкой README."""
    (repo / "proposals" / "README.md").write_text(
        "| #  | Документ |\n| 20 | отклонён, файл удалён |\n", encoding="utf-8"
    )
    assert _run(repo).stdout.strip() == "21"


def test_new_creates_rfc_skeleton_and_next_call_moves_on(repo: Path) -> None:
    created = _run(repo, "--new", "my-idea", "--title", "Моя идея")
    assert created.returncode == 0, created.stderr
    assert created.stdout.strip() == "proposals/08-my-idea.md"
    text = (repo / "proposals" / "08-my-idea.md").read_text(encoding="utf-8")
    assert text.startswith("---\ntype: rfc\n---\n\n# 08 — Моя идея\n")
    assert _run(repo).stdout.strip() == "09"


def test_new_rejects_bad_slug(repo: Path) -> None:
    result = _run(repo, "--new", "Bad Slug")
    assert result.returncode == 2
    assert not list((repo / "proposals").glob("08-*"))


def test_folder_outside_repo_is_rejected(repo: Path) -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "../escape", "--no-fetch", "--new", "x"],
        cwd=repo,
        env=_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    assert not (repo.parent / "escape").exists()
