"""COR-050: теги версий проекта — порядок, источник, недоступный репозиторий."""

from __future__ import annotations

import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from cod_doc.services import release_tags

if TYPE_CHECKING:
    from pathlib import Path

URL = "https://git.example/x/y"


@pytest.fixture(autouse=True)
def _fresh_cache() -> None:
    release_tags._cache.clear()


def _repo(root: Path, *tags: str) -> None:
    def git(*args: str) -> None:
        ident = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        subprocess.run(["git", "-C", str(root), *ident, *args], check=True, capture_output=True)

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "x")
    for tag in tags:
        git("tag", tag)


def test_versions_go_newest_first_and_other_tags_are_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(
        tmp_path, "v1.9.0", "v1.10.0", "v2.0.0-rc.9", "v2.0.0-rc.10", "v2.0.0", "latest", "b/v3.0"
    )
    monkeypatch.setenv("GIT_DIR", "/nonexistent")  # как внутри git-хука
    assert release_tags.version_tags(tmp_path, None) == [
        "v2.0.0",
        "v2.0.0-rc.10",
        "v2.0.0-rc.9",
        "v1.10.0",
        "v1.9.0",
    ]


def test_repository_answer_is_cached_and_failure_falls_back_to_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo(tmp_path, "v0.1.0")
    calls: list[tuple[str, ...]] = []
    answer: list[Any] = ["a1\trefs/tags/v3.0.0\nb2\trefs/tags/v3.1.0\n"]
    real = release_tags._git

    def git(*args: str) -> str | None:
        calls.append(args)
        return answer[0] if args[0] == "ls-remote" else real(*args)

    monkeypatch.setattr(release_tags, "_git", git)
    assert release_tags.version_tags(tmp_path, URL) == ["v3.1.0", "v3.0.0"]
    assert release_tags.version_tags(tmp_path, URL) == ["v3.1.0", "v3.0.0"]
    assert len(calls) == 1

    release_tags._cache.clear()
    answer[0] = None
    for _ in range(2):
        assert release_tags.version_tags(tmp_path, URL) == ["v0.1.0"]
    assert sum(c[0] == "ls-remote" for c in calls) == 2  # неудача тоже запомнена


def test_no_source_or_a_hanging_one_is_an_empty_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert release_tags.version_tags(tmp_path, None) == []

    def hang(*_a: Any, timeout: float, **_k: Any) -> None:
        raise subprocess.TimeoutExpired("git", timeout)

    monkeypatch.setattr(subprocess, "run", hang)
    assert release_tags.version_tags(None, URL) == []
