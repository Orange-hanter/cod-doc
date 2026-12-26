"""Потолок на явные ``Any`` в ``cod_doc/`` (DEBT-083).

Считаются упоминания имени ``Any`` в коде по AST: аннотации, ``cast``, алиасы.
Ошибка ``explicit-any`` у mypy для этого не годится: она срабатывает и на каждом
``class X(BaseModel)`` и ``mcp: FastMCP``, где ``Any`` пришёл из чужой библиотеки.

Потолок задан по файлам и только снижается. Вместо ``Any``: ``TypedDict`` для своих
ответов, pydantic для чужого ввода, ``JsonObject`` для произвольного JSON, ``object``
там, где значение только передают дальше (standards/code-quality §2).
"""

from __future__ import annotations

import ast
import tomllib
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]

#: файл → сколько ``Any`` в нём осталось. Новых строк не добавлять.
CEILING: dict[str, int] = {
    # строки таблицы у каждой страницы свои: SortKey.value и tiebreak принимают любую
    "cod_doc/api/web/sorting.py": 4,
    # сигнатуры EmbeddingFunction задаёт chromadb
    "cod_doc/core/embeddings/chroma_ef.py": 4,
    # sentence-transformers — опциональная зависимость, её типов в окружении нет
    "cod_doc/core/embeddings/local.py": 2,
    "cod_doc/infra/migrations/versions/20261202_0060_assist.py": 1,
    # «ключ ↔ тип аргумента обработчика» держит subscribe[E], словарь этого не выразит
    "cod_doc/services/doc_events.py": 1,
}


def _count(source: str) -> int:
    return sum(
        (isinstance(node, ast.Name) and node.id == "Any")
        or (isinstance(node, ast.Attribute) and node.attr == "Any")
        for node in ast.walk(ast.parse(source))
    )


def _explicit_any() -> Counter[str]:
    found: Counter[str] = Counter()
    for path in (REPO_ROOT / "cod_doc").rglob("*.py"):
        if count := _count(path.read_text(encoding="utf-8")):
            found[path.relative_to(REPO_ROOT).as_posix()] = count
    return found


def test_explicit_any_does_not_grow() -> None:
    found = _explicit_any()
    grown = {f: (CEILING.get(f, 0), n) for f, n in found.items() if n > CEILING.get(f, 0)}
    assert not grown, (
        f"явных Any стало {found.total()} (потолок {sum(CEILING.values())}); "
        f"выросло, файл: (потолок, сейчас): {grown}"
    )


def test_ceiling_is_tight() -> None:
    """Убрал ``Any`` — опусти потолок, иначе он снова наберётся."""
    found = _explicit_any()
    slack = {f: (limit, found[f]) for f, limit in CEILING.items() if found[f] < limit}
    assert not slack, f"опусти CEILING, файл: (потолок, сейчас): {slack}"


def test_no_file_is_exempt_from_ann401() -> None:
    """Список исключений ANN401 пуст: голый ``Any`` в сигнатуре ruff ловит везде."""
    config = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ignores: dict[str, list[str]] = config["tool"]["ruff"]["lint"]["per-file-ignores"]
    exempt = sorted(p for p, codes in ignores.items() if "ANN401" in codes and "tests" not in p)
    assert exempt == []


def test_counter_sees_every_spelling() -> None:
    source = "import typing\nfrom typing import Any\nx: dict[str, Any]\ny: typing.Any\n"
    assert _count(source) == 2
