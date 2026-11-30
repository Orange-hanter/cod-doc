"""ASI-014: ``request_identity.suspended()`` зовут только перечисленные модули (RFC 37 §15.5).

Блок снимает привязку токена: внутри него ``check_write`` не срабатывает. Новый
вызывающий — осознанное решение, поэтому список закрытый и с причиной.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path

from cod_doc.services import request_identity

PACKAGE_DIR = Path(__file__).resolve().parents[2] / "cod_doc"
MIN_REASON = 20

#: Путь от ``cod_doc/`` → почему блок здесь допустим.
ALLOWED: dict[str, str] = {
    "services/access_service.py": "служебный журнал хранилища доступа: роль admin проверена до блока",
    "services/link_service/resolver.py": "пересчёт производной таблицы link от author=system",
    "services/routine_service.py": "прогон рутины от routine:<name>; право запуска проверено до блока",
    "services/assist_service/audit.py": "события assist.* от agent:assist; единственная точка эмита",
}


def _has_call(tree: ast.AST) -> bool:
    """Есть вызов ``suspended(...)`` или ``request_identity.suspended(...)``."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        if isinstance(fn, ast.Name) and fn.id == "suspended":
            return True
        if (
            isinstance(fn, ast.Attribute)
            and fn.attr == "suspended"
            and isinstance(fn.value, ast.Name)
            and fn.value.id == "request_identity"
        ):
            return True
    return False


def _callers(files: dict[str, str]) -> set[str]:
    return {rel for rel, source in files.items() if _has_call(ast.parse(source))}


def test_suspended_callers_are_listed() -> None:
    sources = {
        p.relative_to(PACKAGE_DIR).as_posix(): p.read_text(encoding="utf-8")
        for p in PACKAGE_DIR.rglob("*.py")
        if "__pycache__" not in p.parts
    }
    assert _callers(sources) == set(ALLOWED)
    assert all(len(reason) >= MIN_REASON for reason in ALLOWED.values())


def test_detector_catches_new_caller() -> None:
    synthetic = {
        "services/new_thing.py": (
            "from cod_doc.services import request_identity\n"
            "def f():\n    with request_identity.suspended():\n        pass\n"
        ),
        "services/bare.py": "def f():\n    with suspended():\n        pass\n",
        "services/other.py": "def f():\n    with cap.suspended(session):\n        pass\n",
    }
    assert _callers(synthetic) == {"services/new_thing.py", "services/bare.py"}


def test_suspended_docstring_lists_callers() -> None:
    doc = inspect.getdoc(request_identity.suspended) or ""
    for rel in ALLOWED:
        name = rel.removeprefix("services/").removesuffix(".py").replace("/", ".")
        assert name in doc, f"{name} не назван в докстринге suspended()"
