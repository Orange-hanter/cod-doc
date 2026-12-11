"""PER-013 (RFC 42 §4.3, фаза B): роль истории читают с рёбер acted_by/concerns.

Колонку ``user_story.persona`` удаляет фаза C (PER-015). До неё код в
``cod_doc/`` не читает атрибут ``.persona`` нигде, кроме мест из
``ALLOWLIST``: переходная запись, единственный откат на старый текст
(``story_service.role_labels``) и объекты, которые историей не являются.
Тип получателя AST не знает, поэтому список — по функциям, с обоснованием;
он только сокращается.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
PACKAGE_DIR = REPO_ROOT / "cod_doc"

#: (файл, функция) → почему здесь можно читать ``.persona``.
ALLOWLIST: dict[tuple[str, str], str] = {
    ("cod_doc/services/story_service/personas.py", "role_labels"): (
        "единственный откат на старый текст для истории без исполнителя; PER-015 удаляет его"
    ),
    ("cod_doc/services/story_service/personas.py", "set_personas"): (
        "переходная запись: сравнивает старый производный текст с новым"
    ),
    ("cod_doc/services/story_service/crud.py", "create"): (
        "переходная запись: возвращает текст, который переписал set_personas"
    ),
    ("cod_doc/infra/repositories/story_repo.py", "_to_domain"): "отображение самой колонки",
    ("cod_doc/infra/repositories/story_repo.py", "_to_model"): "отображение самой колонки",
    ("cod_doc/services/persona_normalize.py", "plan"): (
        "нормализатор переводит старый текст в рёбра (RFC 42 §4.1); StoryIn, не история"
    ),
    ("cod_doc/services/persona_normalize.py", "draft"): (
        "нормализатор читает старый текст, чтобы перевести его в рёбра (RFC 42 §4.1)"
    ),
    ("cod_doc/services/ai_generate.py", "resolve_story_roles"): "StoryDraft — черновик LLM",
    ("cod_doc/mcp/tools/persona_tools.py", "_rows"): "строка справочника: r.persona — PersonaModel",
    ("cod_doc/cli/persona.py", "_list"): "строка справочника: r.persona — PersonaModel",
}


def _persona_reads(py_file: Path) -> list[tuple[str, int]]:
    """(функция, строка) каждого чтения атрибута ``.persona``."""
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, func: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = func
            if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef):
                name = child.name
            if (
                isinstance(child, ast.Attribute)
                and child.attr == "persona"
                and isinstance(child.ctx, ast.Load)
            ):
                found.append((name, child.lineno))
            visit(child, name)

    visit(tree, "<module>")
    return found


def test_story_persona_column_is_read_only_through_role_labels() -> None:
    violations: list[str] = []
    for py_file in sorted(PACKAGE_DIR.rglob("*.py")):
        if "__pycache__" in py_file.parts or "migrations" in py_file.parts:
            continue
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        for func, lineno in _persona_reads(py_file):
            if (rel, func) not in ALLOWLIST:
                violations.append(f"{rel}:{lineno} ({func})")
    assert violations == [], (
        "роль истории читается из колонки user_story.persona мимо рёбер "
        "(RFC 42 §4.3; откат — только story_service.role_labels):\n  " + "\n  ".join(violations)
    )


def test_allowlist_has_no_stale_entries() -> None:
    live = set()
    for py_file in PACKAGE_DIR.rglob("*.py"):
        if "__pycache__" in py_file.parts or "migrations" in py_file.parts:
            continue
        rel = py_file.relative_to(REPO_ROOT).as_posix()
        live |= {(rel, func) for func, _ in _persona_reads(py_file)}
    assert set(ALLOWLIST) - live == set()
