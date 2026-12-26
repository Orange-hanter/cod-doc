"""Тонкий клиент GitHub поверх `gh` CLI (SYM-010, RFC 22 §3.5).

Обратное направление симбиоза: SYM-009 читал из PR (`gh run download` в
`cli/cmd_ingest.py`), здесь cod-doc **пишет** в PR. Правило то же самое —
единственное место, где мы шеллимся в `gh`, чтобы поверхности (CLI, MCP)
подменяли одну функцию в тестах, а не три.

Гарантии модуля:

- **read-only по чужому рабочему дереву**: используются только `gh pr view`,
  `gh pr list`, `gh pr create/edit` с явной `--head`, `gh api` и
  `gh repo view`; ни `git`-команд, ни записи файлов;
- **идемпотентность**: :func:`upsert_marker_comment` ищет свой комментарий по
  маркеру и делает `PATCH`, а не новый `POST`. Повторный прогон обязан вернуть
  тот же ``comment_id``.
"""

from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, TypeAdapter, ValidationError

__all__ = [
    "CommentRef",
    "GhComment",
    "GhError",
    "PullRequestRef",
    "ensure_draft_pr",
    "find_marker_comment",
    "pr_changed_files",
    "resolve_repo",
    "upsert_marker_comment",
]


class GhError(RuntimeError):
    """`gh` отсутствует, не авторизован или вернул ненулевой код."""


@dataclass(slots=True, frozen=True)
class CommentRef:
    """Ссылка на комментарий PR + что именно с ним сделали."""

    comment_id: int
    url: str
    action: str  # created | updated | unchanged | skipped


@dataclass(slots=True, frozen=True)
class PullRequestRef:
    """Открытый PR ветки и что с ним сделали: created | updated | unchanged."""

    url: str
    action: str


class GhComment(BaseModel):
    """Комментарий issue из REST API GitHub (прочие поля не читаем)."""

    id: int
    body: str | None = None
    html_url: str | None = None


class _GhFile(BaseModel):
    path: str | None = None


class _GhPrFiles(BaseModel):
    files: list[_GhFile] | None = None


class _GhListedPr(BaseModel):
    url: str | None = None
    body: str | None = None


_COMMENTS = TypeAdapter(list[GhComment])
_PULLS = TypeAdapter(list[_GhListedPr])


def _parse[T](adapter: TypeAdapter[T], out: str, command: str) -> T:
    try:
        return adapter.validate_json(out)
    except ValidationError as exc:
        raise GhError(f"неожиданный ответ GitHub на {command}: {out[:200]!r}") from exc


def _run_gh(args: list[str], *, cwd: Path | None = None) -> str:
    """Выполнить `gh` и вернуть stdout; любая неудача → :class:`GhError`."""
    cmd = ["gh", *args]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=True,
            cwd=str(cwd) if cwd is not None else None,
        )
    except FileNotFoundError as exc:
        raise GhError("`gh` CLI не найден. Установи GitHub CLI.") from exc
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip() or str(exc)
        raise GhError(f"`gh {' '.join(args)}` завершилась с ошибкой: {stderr}") from exc
    return proc.stdout


def _repo_args(repo: str | None) -> list[str]:
    return ["--repo", repo] if repo else []


def resolve_repo(*, repo: str | None = None, cwd: Path | None = None) -> str:
    """Вернуть ``OWNER/NAME``: явный ``repo`` или вывод `gh repo view` в ``cwd``."""
    if repo:
        return repo
    out = _run_gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"], cwd=cwd)
    name = out.strip()
    if not name:
        raise GhError("не удалось определить репозиторий: передай --repo OWNER/NAME")
    return name


def pr_changed_files(pr: int, *, repo: str | None = None, cwd: Path | None = None) -> list[str]:
    """Список repo-относительных путей, затронутых pull request'ом."""
    out = _run_gh(["pr", "view", str(pr), *_repo_args(repo), "--json", "files"], cwd=cwd)
    listing = _parse(TypeAdapter(_GhPrFiles), out or "{}", "pr view")
    return [item.path for item in listing.files or [] if item.path]


def find_marker_comment(
    pr: int,
    marker: str,
    *,
    repo: str | None = None,
    cwd: Path | None = None,
) -> GhComment | None:
    """Найти собственный комментарий PR по маркеру.

    Возвращает комментарий GitHub или ``None``. Если маркеров
    почему-то несколько (гонка двух прогонов), берётся самый старый — тогда
    последующие прогоны сходятся к одному комментарию, а не мигают между ними.
    """
    repo_name = resolve_repo(repo=repo, cwd=cwd)
    out = _run_gh(
        ["api", "--paginate", f"repos/{repo_name}/issues/{pr}/comments"],
        cwd=cwd,
    )
    comments = _parse(_COMMENTS, out or "[]", "api issues/comments")
    matches = [c for c in comments if marker in (c.body or "")]
    return min(matches, key=lambda c: c.id, default=None)


def upsert_marker_comment(
    pr: int,
    body: str,
    marker: str,
    *,
    repo: str | None = None,
    cwd: Path | None = None,
) -> CommentRef:
    """Создать или обновить комментарий PR под маркером ``marker``.

    Идемпотентность держится на маркере в теле комментария: он же и ключ
    поиска. Тело совпало байт в байт — ничего не пишем и возвращаем
    ``action="unchanged"``, чтобы прогон не плодил бесполезных правок в ленте
    чужого PR.
    """
    if marker not in body:
        raise GhError("тело комментария обязано содержать маркер идемпотентности")
    repo_name = resolve_repo(repo=repo, cwd=cwd)
    existing = find_marker_comment(pr, marker, repo=repo_name, cwd=cwd)

    if existing is not None and (existing.body or "") == body:
        return CommentRef(
            comment_id=existing.id,
            url=existing.html_url or "",
            action="unchanged",
        )

    # `gh api -F body=@file` читает значение из файла — иначе тело с переводами
    # строк и обратными кавычками пришлось бы экранировать для argv.
    with tempfile.TemporaryDirectory(prefix="cod-doc-drift-gate-") as td:
        body_file = Path(td) / "comment.md"
        body_file.write_text(body, encoding="utf-8")
        if existing is None:
            endpoint = f"repos/{repo_name}/issues/{pr}/comments"
            method = "POST"
            action = "created"
        else:
            endpoint = f"repos/{repo_name}/issues/comments/{existing.id}"
            method = "PATCH"
            action = "updated"
        out = _run_gh(
            ["api", "--method", method, endpoint, "-F", f"body=@{body_file}"],
            cwd=cwd,
        )

    written = _parse(TypeAdapter(GhComment), out or "{}", f"{method} {endpoint}")
    return CommentRef(comment_id=written.id, url=written.html_url or "", action=action)


def ensure_draft_pr(
    *,
    head: str,
    base: str,
    title: str,
    body: str,
    repo: str | None = None,
    cwd: Path | None = None,
) -> PullRequestRef:
    """Один открытый PR ветки ``head``: найти или создать draft, тело — свежее.

    ACU-003 (RFC 28 §3.8): куратор держит ровно один PR синхронизации и
    дополняет его. Тело сравнивается байт в байт, как у комментария-маркера:
    неизменившееся не переписывается.
    """
    repo_name = resolve_repo(repo=repo, cwd=cwd)
    list_args = ["pr", "list", "--repo", repo_name, "--head", head, "--state", "open"]
    listed = _run_gh([*list_args, "--json", "url,body"], cwd=cwd)
    found = _parse(_PULLS, listed or "[]", "pr list")
    existing = found[0] if found else None
    with tempfile.TemporaryDirectory(prefix="cod-doc-curator-pr-") as td:
        body_file = Path(td) / "body.md"
        body_file.write_text(body, encoding="utf-8")
        if existing is None:
            create_args = ["pr", "create", "--repo", repo_name, "--draft", "--head", head]
            created = _run_gh(
                [*create_args, "--base", base, "--title", title, "--body-file", str(body_file)],
                cwd=cwd,
            )
            return PullRequestRef(url=created.strip().splitlines()[-1], action="created")
        url = existing.url or ""
        if (existing.body or "") == body:
            return PullRequestRef(url=url, action="unchanged")
        _run_gh(["pr", "edit", url, "--repo", repo_name, "--body-file", str(body_file)], cwd=cwd)
    return PullRequestRef(url=url, action="updated")
