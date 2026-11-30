"""DEBT-028: литерал-автор с явным префиксом не проваливается в ``human`` молча.

``actor_kind_for_author`` — единственная точка вывода роли (ADR-012). Неизвестный
префикс она относит к ``human`` (ветка legacy-формы), поэтому автор вроде
``ai:expand`` записывал правки модели как правки человека. Гейт обходит AST
``cod_doc/`` и требует: строковый литерал-автор, содержащий ``:``, либо
начинается с ``human:``, либо функция выводит для него не ``human``.

Своего множества префиксов гейт не заводит — проверка идёт через саму
функцию, второй точки вывода нет.

Что считается литералом-автором:

- именованные аргументы вызовов и значения по умолчанию параметров с именами
  из ``_AUTHOR_NAMES``;
- модульные константы, имя которых оканчивается на ``AUTHOR``.

У f-строки проверяется ведущая константная часть до первой подстановки;
f-строка, которая начинается с подстановки, пропускается. ``resolved_by`` не
входит: в ``sync_service`` это поле маркера конфликта (``sync:chain``), а не
автор журнала.
"""

from __future__ import annotations

import ast
from pathlib import Path

from cod_doc.domain.entities import ActorKind, actor_kind_for_author

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "cod_doc"

_AUTHOR_NAMES = frozenset({"author", "requested_by", "actor_id", "cancelled_by"})

# (путь от корня репо, ведущая часть литерала) → почему ``human`` здесь намеренный.
# Список только сокращается; устаревшая запись роняет test_allowlist_is_tight.
ALLOWLIST: dict[tuple[str, str], str] = {
    ("cod_doc/services/approval_service.py", "approval:"): (
        "автор авто-перехода задачи в in_review по решению approval; смена префикса "
        "меняет записи журнала существующего пути — отдельное решение (RFC 37 OQ-4)"
    ),
    ("cod_doc/services/update_service.py", "cli:update"): (
        "за `cod-doc update` стоит человек, запустивший команду: роль human намеренна"
    ),
    ("cod_doc/services/repair_service.py", "cli:update"): (
        "фаза D той же команды `cod-doc update`: роль human намеренна"
    ),
}


def _literal_head(node: ast.expr) -> str | None:
    """Строка литерала или ведущая константная часть f-строки."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr) and node.values:
        first = node.values[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            return first.value
    return None


def _author_literals(tree: ast.AST) -> list[tuple[int, str]]:
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            for kw in node.keywords:
                if kw.arg in _AUTHOR_NAMES and (head := _literal_head(kw.value)) is not None:
                    found.append((kw.value.lineno, head))
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            args = node.args
            positional = [*args.posonlyargs, *args.args]
            pairs = list(
                zip(positional[len(positional) - len(args.defaults) :], args.defaults, strict=True)
            )
            pairs += [
                (a, d)
                for a, d in zip(args.kwonlyargs, args.kw_defaults, strict=True)
                if d is not None
            ]
            for arg, default in pairs:
                if arg.arg in _AUTHOR_NAMES and (head := _literal_head(default)) is not None:
                    found.append((default.lineno, head))
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names = [t.id for t in targets if isinstance(t, ast.Name)]
            if (
                node.value is not None
                and any(n.endswith("AUTHOR") for n in names)
                and (head := _literal_head(node.value)) is not None
            ):
                found.append((node.value.lineno, head))
    return found


def _violates(literal: str) -> bool:
    if ":" not in literal or literal.startswith("human:"):
        return False
    return actor_kind_for_author(literal) is ActorKind.HUMAN


def _allowed(rel: str, literal: str) -> bool:
    return any(rel == path and literal.startswith(prefix) for path, prefix in ALLOWLIST)


def _scan() -> list[tuple[str, int, str]]:
    hits: list[tuple[str, int, str]] = []
    for path in sorted(PKG.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        hits += [(rel, line, lit) for line, lit in _author_literals(tree) if _violates(lit)]
    return hits


def test_author_literals_have_known_prefix() -> None:
    bad = [f"{rel}:{line}: {lit!r}" for rel, line, lit in _scan() if not _allowed(rel, lit)]
    assert not bad, (
        "литерал-автор с префиксом, который actor_kind_for_author относит к human "
        "(запись выглядела бы правкой человека); используйте `agent:`/`routine:`/`system` "
        "или впишите обоснование в ALLOWLIST:\n" + "\n".join(bad)
    )


def test_allowlist_is_tight() -> None:
    hits = _scan()
    stale = [
        f"{path}: {prefix!r}"
        for path, prefix in ALLOWLIST
        if not any(rel == path and lit.startswith(prefix) for rel, _, lit in hits)
    ]
    assert not stale, "записи ALLOWLIST больше не встречаются в коде:\n" + "\n".join(stale)


def test_gate_catches_unknown_prefix() -> None:
    """Сам гейт: неизвестный префикс ловится, известные — нет."""
    tree = ast.parse(
        "f(author='ai:expand')\n"
        "def g(requested_by='agent:curator'): ...\n"
        "REPAIR_AUTHOR = 'routine:repair'\n"
        "h(author=f'bot:{x}')\n"
        "k(author='human:dakh', actor_id='mcp')\n"
    )
    flagged = [lit for _, lit in _author_literals(tree) if _violates(lit)]
    assert flagged == ["ai:expand", "bot:"]
