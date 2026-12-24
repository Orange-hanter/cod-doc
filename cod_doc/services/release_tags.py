"""Теги версий проекта: что подставить в «какую версию проверяете» (COR-050).

Источник — репозиторий проекта (``repo_url`` в реестре): на сервере клона обычно нет, а в
локальном теги бывают не дотянуты. Нет адреса или ответа — git в каталоге проекта. Нет и
там — пустой список: версию вводит человек, ошибкой это не считается.

Ответ репозитория живёт в памяти процесса ``_TTL_S``; неудача — ``_FAILURE_TTL_S``, чтобы
недоступный адрес не задерживал каждое открытие страницы на весь таймаут.
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from pathlib import Path

__all__ = ["version_tags"]

_TIMEOUT_S: Final = 5.0
_TTL_S: Final = 300.0
_FAILURE_TTL_S: Final = 60.0
#: git не установлен или не ответил вовремя.
_GIT_FAILURES: Final = (OSError, subprocess.TimeoutExpired)
#: ``v1.5.0``, ``1.5``, ``v2.0.0-rc.1``; служебные метки (``backup/…``, ``latest``) — не версии.
_VERSION: Final = re.compile(r"v?(\d+(?:\.\d+)+)(?:[-.+]?([A-Za-z][\w.+-]*))?")

_cache: dict[str, tuple[float, list[str]]] = {}


def version_tags(root: Path | None, repo_url: str | None) -> list[str]:
    """Теги версий, новые первыми; пустой список — взять их неоткуда."""
    found = _remote(repo_url) if repo_url else []
    if not found and root is not None and (root / ".git").exists():
        found = _versions(_git("-C", str(root), "tag", "--list") or "")
    return found


def _remote(url: str) -> list[str]:
    now = time.monotonic()
    cached = _cache.get(url)
    if cached is not None and now < cached[0]:
        return cached[1]
    out = _git("ls-remote", "--tags", "--refs", "--", url)
    tags = _versions(out or "")
    _cache[url] = (time.monotonic() + (_FAILURE_TTL_S if out is None else _TTL_S), tags)
    return tags


def _git(*args: str) -> str | None:
    """Вывод git; ``None`` — git нет, адрес недоступен или вышло время."""
    # GIT_DIR и прочее из хука увели бы команду в чужой репозиторий.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": "https:http:ssh",
        "GIT_SSH_COMMAND": "ssh -oBatchMode=yes -oConnectTimeout=3",
    }
    try:
        proc = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=_TIMEOUT_S,
            env=env,
            stdin=subprocess.DEVNULL,
        )
    except _GIT_FAILURES:
        return None
    return proc.stdout if proc.returncode == 0 else None


def _versions(output: str) -> list[str]:
    names = {line.split("refs/tags/")[-1].strip() for line in output.splitlines()}
    known = [(m, name) for name in names if (m := _VERSION.fullmatch(name))]
    return [name for m, name in sorted(known, key=_order, reverse=True)]


def _order(item: tuple[re.Match[str], str]) -> tuple[list[int], bool, list[tuple[int, str]], str]:
    """Номер, затем выпуск выше предварительных, затем ``rc.10`` выше ``rc.9``."""
    m, name = item
    numbers = [int(n) for n in m.group(1).split(".")]
    while numbers and numbers[-1] == 0:
        numbers.pop()
    suffix = m.group(2) or ""
    parts = [(int(p), "") if p.isdigit() else (-1, p) for p in re.findall(r"\d+|[A-Za-z]+", suffix)]
    return numbers, not suffix, parts, name
