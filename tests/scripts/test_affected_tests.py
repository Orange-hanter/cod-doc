"""Отбор затронутых тестов и то, какой гейт зовёт ``pre-push``.

Репозиторий здесь одноразовый: отбор читает файлы и git, код проекта не запускает.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "affected_tests.py"
HOOK = REPO_ROOT / "hooks" / "pre-push"
_ZERO = "0" * 40

FILES = {
    "cod_doc/__init__.py": "",
    "cod_doc/config.py": "",
    "cod_doc/services/__init__.py": "",
    "cod_doc/services/plan.py": "def plan(): ...\n",
    "cod_doc/services/report.py": "def report():\n    from .plan import plan\n    return plan()\n",
    "cod_doc/services/far.py": "from cod_doc.services import report\n",
    "cod_doc/services/other.py": "",
    "cod_doc/pkg/__init__.py": "from cod_doc.pkg.inner import act\n",
    "cod_doc/pkg/inner.py": "def act(): ...\n",
    "cod_doc/page.py": "from cod_doc import pkg\n",
    "tests/api/test_act.py": "from cod_doc import page\n",
    "tests/conftest.py": "",
    "tests/services/conftest.py": "",
    "tests/services/test_plan.py": "from cod_doc.services.plan import plan\n",
    "tests/services/test_report.py": "def test_r():\n    from cod_doc.services import report\n",
    "tests/services/test_far.py": "import cod_doc.services.far\n",
    "tests/services/test_other.py": "from cod_doc.services import other\n",
    "tests/api/test_page.py": 'TEMPLATE = "page.html"\n',
    "tests/cli/test_completion_drift.py": "",
    "templates/page.html": "",
    "README.md": "",
}


def _git(cwd: Path, *args: str) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    for name, body in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    _git(root, "init", "-q", "--initial-branch=main")
    for key, value in {"user.email": "t@e.x", "user.name": "t", "commit.gpgsign": "false"}.items():
        _git(root, "config", key, value)
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    _git(root, "checkout", "-q", "-b", "topic")
    return root


def _touch(root: Path, name: str) -> None:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((path.read_text(encoding="utf-8") if path.exists() else "") + "\nX = 1\n")


def _affected(root: Path, base: str = "main") -> list[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(
        [sys.executable, str(SCRIPT), "--base", base],
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.split()


DRIFT = "tests/cli/test_completion_drift.py"


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        # Прямой импорт и один модуль между ними (импорт внутри функции), но не дальше.
        (
            "cod_doc/services/plan.py",
            ["tests/services/test_plan.py", "tests/services/test_report.py"],
        ),
        # Переход через __init__ пакета шагом не считается: inner → pkg → page → тест.
        ("cod_doc/pkg/inner.py", ["tests/api/test_act.py"]),
        ("cod_doc/services/other.py", ["tests/services/test_other.py"]),
        ("tests/services/test_other.py", ["tests/services/test_other.py"]),
        ("templates/page.html", ["tests/api/test_page.py"]),
        (
            "tests/services/conftest.py",
            [f"tests/services/test_{name}.py" for name in ("far", "other", "plan", "report")],
        ),
    ],
)
def test_selects_the_tests_a_change_reaches(repo: Path, changed: str, expected: list[str]) -> None:
    _touch(repo, changed)
    assert sorted(_affected(repo)) == sorted([*expected, DRIFT])


@pytest.mark.parametrize(
    "changed",
    ["uv.lock", "tests/conftest.py", "cod_doc/config.py", "cod_doc/infra/models/story.py"],
)
def test_a_change_under_everything_needs_the_full_suite(repo: Path, changed: str) -> None:
    _touch(repo, changed)
    assert _affected(repo) == ["tests/"]


def test_committed_and_untracked_changes_both_count(repo: Path) -> None:
    _touch(repo, "cod_doc/services/other.py")
    _git(repo, "commit", "-qam", "change")
    _touch(repo, "tests/services/test_new.py")
    assert _affected(repo) == [
        DRIFT,
        "tests/services/test_new.py",
        "tests/services/test_other.py",
    ]


def test_nothing_changed_selects_nothing(repo: Path) -> None:
    assert _affected(repo) == []


def test_unknown_base_falls_back_to_the_full_suite(repo: Path) -> None:
    assert _affected(repo, base="origin/none") == ["tests/"]


@pytest.mark.parametrize(
    ("remote_ref", "env", "expected"),
    [
        ("refs/heads/feat/x", {}, "args: --affected"),
        ("refs/heads/feat/x", {"GATE_FULL": "1"}, "args:"),
        ("refs/heads/main", {}, "args:"),
        ("refs/heads/develop", {}, "args:"),
        ("refs/tags/v1.0.0", {}, "args:"),
    ],
)
def test_pre_push_runs_the_full_gate_only_where_ci_has_not(
    repo: Path, remote_ref: str, env: dict[str, str], expected: str
) -> None:
    gate = repo / "scripts" / "gate.sh"
    gate.parent.mkdir()
    gate.write_text('#!/usr/bin/env bash\necho "args:${1:+ $1}"\n', encoding="utf-8")
    gate.chmod(0o755)
    bash = shutil.which("bash")
    assert bash is not None
    clean = {k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "GATE_", "SKIP_"))}
    done = subprocess.run(
        [bash, str(HOOK)],
        cwd=repo,
        env={**clean, **env},
        input=f"refs/heads/topic {'1' * 40} {remote_ref} {_ZERO}\n",
        check=True,
        capture_output=True,
        text=True,
    )
    assert done.stdout.strip() == expected
