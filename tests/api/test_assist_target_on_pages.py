"""ASI-077 (RFC 37 §16.3, §19.1, §22.3): каждая страница проекта передаёт ``assist_target``.

Статический гейт без запуска приложения: рантайм-обход маршрутов потребовал бы посева
каждой сущности. Обработчик в ``cod_doc/api/web/pages/*.py``, отдающий шаблон-страницу
(не ``_frag/`` и расширяет ``base.html``), обязан содержать константу ``"assist_target"``
в своём теле — контекст, собранный вспомогательной функцией, не засчитывается. Имя шаблона —
литерал или условное выражение из литералов; иное — нарушение (кроме ``DYNAMIC_NAMES``).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from cod_doc.api.web import assist_ui

REPO_ROOT = Path(__file__).resolve().parents[2]
PAGES_DIR = REPO_ROOT / "cod_doc" / "api" / "web" / "pages"
TEMPLATES_DIR = REPO_ROOT / "cod_doc" / "templates" / "web"
PROJECT_LENS = REPO_ROOT / "cod_doc" / "skills" / "assist" / "lenses" / "project.md"

#: Страницы без ассистента. Список только сокращается: новая страница проекта сюда не идёт.
ALLOWLIST: dict[str, str] = {
    "index.html": "страница узла: список проектов, проекта нет",
    "settings.html": "страница узла: конфиг узла, только оператор",
    "standards/list.html": "страница узла: стандарты общие для всех проектов",
    "standards/show.html": "страница узла: стандарты общие для всех проектов",
    "ui_kit.html": "страница узла: витрина кита",
    "auth_error.html": "вход OIDC: проекта и сессии ещё нет",
}
#: (модуль, функция) с вычисляемым именем шаблона. Только сокращается.
DYNAMIC_NAMES: dict[tuple[str, str], str] = {
    ("assist.py", "_fragment"): "все вызывающие передают литерал _frag/…",
}

_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _template_names(node: ast.expr) -> list[str] | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.IfExp):
        body, orelse = _template_names(node.body), _template_names(node.orelse)
        return body + orelse if body is not None and orelse is not None else None
    return None


def _is_page(name: str, templates_dir: Path) -> bool:
    """Не ``_frag/`` и расширяет ``base.html``; файла нет — страница (fail-closed)."""
    if name.startswith("_frag/"):
        return False
    path = templates_dir / name
    return not path.exists() or '{% extends "base.html" %}' in path.read_text(encoding="utf-8")


def _renders(fn: ast.AST) -> list[ast.Call]:
    return [
        c
        for c in ast.walk(fn)
        if isinstance(c, ast.Call)
        and isinstance(c.func, ast.Attribute)
        and c.func.attr == "TemplateResponse"
    ]


def _has_target(fn: ast.AST) -> bool:
    return any(isinstance(n, ast.Constant) and n.value == "assist_target" for n in ast.walk(fn))


def scan(source: str, module: str, templates_dir: Path = TEMPLATES_DIR) -> list[str]:
    """Нарушения модуля: ``module:функция:строка шаблон``."""
    out: list[str] = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, _FUNCS):
            continue
        for call in _renders(fn):
            names = _template_names(call.args[1]) if len(call.args) > 1 else None
            if names is None:
                if (module, fn.name) not in DYNAMIC_NAMES:
                    out.append(f"{module}:{fn.name}:{call.lineno} <вычисляемое имя шаблона>")
                continue
            for name in names:
                if _is_page(name, templates_dir) and name not in ALLOWLIST and not _has_target(fn):
                    out.append(f"{module}:{fn.name}:{call.lineno} {name}")
    return out


def _modules() -> list[Path]:
    return sorted(p for p in PAGES_DIR.glob("*.py") if p.name != "__init__.py")


def test_every_project_page_passes_assist_target() -> None:
    violations = [v for p in _modules() for v in scan(p.read_text(encoding="utf-8"), p.name)]
    assert violations == [], (
        "страница проекта без assist_target (RFC 37 §16.3): передайте "
        '"assist_target": assist_target(screen=SCREEN_…) в контекст обработчика\n'
        + "\n".join(violations)
    )


def test_allowlists_have_no_stale_entries() -> None:
    """Запись allowlist без живого обработчика удаляется: список только сокращается."""
    rendered: set[str] = set()
    dynamic: set[tuple[str, str]] = set()
    for p in _modules():
        for fn in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if not isinstance(fn, _FUNCS):
                continue
            for call in _renders(fn):
                names = _template_names(call.args[1]) if len(call.args) > 1 else None
                if names is None:
                    dynamic.add((p.name, fn.name))
                else:
                    rendered.update(n for n in names if _is_page(n, TEMPLATES_DIR))
    assert sorted(set(ALLOWLIST) - rendered) == []
    assert sorted(set(DYNAMIC_NAMES) - dynamic) == []


def test_gate_detects_missing_target(tmp_path: Path) -> None:
    missing = (
        "def page(request):\n"
        '    return templates.TemplateResponse(request, "project/x.html", {"a": 1})\n'
    )
    assert scan(missing, "x.py", tmp_path) == ["x.py:page:2 project/x.html"]

    keyed = (
        "def page(request):\n"
        '    ctx = {"a": 1, "assist_target": assist_target(screen=SCREEN_X)}\n'
        '    return templates.TemplateResponse(request, "project/x.html", ctx)\n'
    )
    assert scan(keyed, "x.py", tmp_path) == []

    assigned = (
        "def page(request):\n"
        "    ctx = helper()\n"
        '    ctx["assist_target"] = assist_target(screen=SCREEN_X)\n'
        '    return templates.TemplateResponse(request, "project/x.html", ctx)\n'
    )
    assert scan(assigned, "x.py", tmp_path) == []

    fragment = (
        'def frag(request):\n    return templates.TemplateResponse(request, "_frag/x.html", {})\n'
    )
    assert scan(fragment, "x.py", tmp_path) == []

    conditional = (
        "def show(request, peek):\n"
        "    return templates.TemplateResponse(\n"
        '        request, "_frag/peek_x.html" if peek else "project/x.html", {}\n'
        "    )\n"
    )
    assert scan(conditional, "x.py", tmp_path) == ["x.py:show:2 project/x.html"]

    (tmp_path / "plain.html").write_text("<p>без base</p>", encoding="utf-8")
    standalone = (
        'def plain(request):\n    return templates.TemplateResponse(request, "plain.html", {})\n'
    )
    assert scan(standalone, "x.py", tmp_path) == []

    dynamic = "def page(request, name):\n    return templates.TemplateResponse(request, name, {})\n"
    assert scan(dynamic, "x.py", tmp_path) == ["x.py:page:2 <вычисляемое имя шаблона>"]


def _screen_value(node: ast.expr, where: str) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name) and isinstance(getattr(assist_ui, node.id, None), str):
        return str(getattr(assist_ui, node.id))
    raise AssertionError(f"{where}: screen — литерал или константа SCREEN_* из assist_ui")


def _screens() -> dict[str, set[str]]:
    """Экран → шаблоны-страницы обработчиков, которые его передают."""
    found: dict[str, set[str]] = {}
    for p in _modules():
        for fn in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
            if not isinstance(fn, _FUNCS):
                continue
            pages = {
                n
                for call in _renders(fn)
                for n in (_template_names(call.args[1]) or [])
                if _is_page(n, TEMPLATES_DIR)
            }
            for call in ast.walk(fn):
                if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Name)):
                    continue
                if call.func.id != "assist_target":
                    continue
                for kw in call.keywords:
                    if kw.arg == "screen":
                        where = f"{p.name}:{fn.name}"
                        found.setdefault(_screen_value(kw.value, where), set()).update(pages)
    return found


def test_screen_names_are_unique_and_documented() -> None:
    screens = _screens()
    assert screens, "ни одна страница не передаёт screen"
    shared = {s: sorted(t) for s, t in screens.items() if len(t) != 1}
    assert shared == {}, "один экран — одна страница: имя экрана различает, что видит человек"
    table = set(re.findall(r"^\| `([a-z][a-z0-9_]*)` \|", PROJECT_LENS.read_text("utf-8"), re.M))
    assert sorted(set(screens) - table) == [], f"экран не описан в {PROJECT_LENS.name}"
    assert sorted(table - set(screens)) == [], f"в {PROJECT_LENS.name} экран без страницы"
