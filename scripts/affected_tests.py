#!/usr/bin/env python3
"""Какие тесты затронуты изменениями ветки — по графу импортов, без запуска кода.

Печатает файлы тестов по одному в строке. Одна строка ``tests/`` значит «нужен
полный набор»: изменено то, от чего зависит всё (см. ``FULL``), или git не смог
назвать изменения. Пустой вывод — код и тесты не менялись.

Правила отбора:

* изменённый файл теста — он сам; изменённый ``conftest.py`` — весь его каталог;
* изменённый модуль ``cod_doc`` — тесты, которые импортируют его сами или через
  другие модули не дальше ``DEPTH`` шагов; ``__init__.py`` пакета шагом не считается. Без предела граф приводит почти к
  полному набору: сервисы сходятся в сервере MCP и в CLI;
* любой другой файл репозитория — тесты, в тексте которых есть его имя;
* ``ALWAYS`` — сверки сгенерированного и структуры, их ломает правка где угодно.

Это быстрая проверка перед push ветки, а не замена полного прогона: его делает CI.
Замер 2026-12-27: в трёх функциях по очереди поставили ``raise`` — отбор содержал
83 из 87 файлов, упавших в полном прогоне.
"""

from __future__ import annotations

import argparse
import ast
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

DEPTH = 2

#: Изменение здесь задевает почти каждый тест: отбирать нечего.
FULL = (
    "pyproject.toml",
    "uv.lock",
    "alembic.ini",
    "tests/conftest.py",
    "cod_doc/__init__.py",
    "cod_doc/config.py",
    "cod_doc/infra/db.py",
    "cod_doc/infra/models/",
    "cod_doc/infra/migrations/",
)
#: Дешёвые сверки, которые краснеют от правки в далёком месте.
ALWAYS = ("drift", "parity", "profile_counts", "layering", "architecture")


def git(*args: str, cwd: Path) -> list[str]:
    out = subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)
    return [line for line in out.stdout.splitlines() if line]


def changed_files(root: Path, base: str) -> list[str]:
    """Коммиты ветки, незакоммиченное и новые файлы вне git."""
    fork = git("merge-base", base, "HEAD", cwd=root)[0]
    tracked = git("diff", "--name-only", "--no-renames", fork, cwd=root)
    return sorted({*tracked, *git("ls-files", "--others", "--exclude-standard", cwd=root)})


def module_name(path: Path) -> str:
    parts = path.with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def imports(path: Path, module: str) -> set[str]:
    """Все импорты файла, включая отложенные внутри функций."""
    found: set[str] = set()
    package = module if path.name == "__init__.py" else module.rpartition(".")[0]
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = node.module or ""
            if node.level:
                up = package.split(".")
                head = ".".join(up[: len(up) - node.level + 1])
                prefix = f"{head}.{prefix}".rstrip(".")
            found.add(prefix)
            found.update(f"{prefix}.{alias.name}" for alias in node.names)
    return found


def select(root: Path, changed: list[str], depth: int = DEPTH) -> list[str]:
    if any(
        n == rule or (rule.endswith("/") and n.startswith(rule)) for n in changed for rule in FULL
    ):
        return ["tests/"]
    tests = sorted(p.relative_to(root) for p in (root / "tests").rglob("test_*.py"))
    sources = sorted(p.relative_to(root) for p in (root / "cod_doc").rglob("*.py"))
    modules = {module_name(p) for p in sources}
    users: dict[str, set[Path]] = defaultdict(set)
    for path in (*sources, *tests):
        for name in imports(root / path, module_name(path)):
            if name in modules:
                users[name].add(path)

    picked: set[Path] = set()
    other: list[str] = []
    layer: set[str] = set()
    for name in changed:
        path = Path(name)
        if path.name == "conftest.py" and path.parts[0] == "tests":
            picked.update(t for t in tests if path.parent in t.parents)
        elif path in tests:
            picked.add(path)
        elif path.suffix == ".py" and path.parts[0] == "cod_doc":
            layer.add(module_name(path))
        else:
            other.append(path.name)
    if not (picked or layer or other):
        return []

    # Пакет собирает своё содержимое в ``__init__.py``: тест импортирует пакет, а
    # правка лежит в модуле внутри. Этот переход за шаг не считается.
    def with_packages(start: set[str]) -> set[str]:
        found, queue = set(start), list(start)
        while queue:
            for user in users[queue.pop()]:
                name = module_name(user)
                if user.name == "__init__.py" and name not in found:
                    found.add(name)
                    queue.append(name)
        return found

    layer = with_packages(layer)
    seen = set(layer)
    for _ in range(depth):
        reached = {user for module in layer for user in users[module]}
        picked.update(p for p in reached if p.parts[0] == "tests")
        layer = with_packages({module_name(p) for p in reached if p.parts[0] == "cod_doc"}) - seen
        seen |= layer
    if other:
        for test in tests:
            text = (root / test).read_text(encoding="utf-8")
            if any(name in text for name in other):
                picked.add(test)
    picked.update(t for t in tests if any(word in t.name for word in ALWAYS))
    return [str(p) for p in sorted(picked)]


def main() -> int:
    parser = argparse.ArgumentParser(description="Тесты, затронутые изменениями ветки")
    parser.add_argument("--base", default="origin/main")
    args = parser.parse_args()
    root = Path(git("rev-parse", "--show-toplevel", cwd=Path.cwd())[0])
    try:
        changed = changed_files(root, args.base)
    except subprocess.CalledProcessError, IndexError:
        print(f"affected_tests: нет общей базы с {args.base}, нужен полный набор", file=sys.stderr)
        print("tests/")
        return 0
    print("\n".join(select(root, changed)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
