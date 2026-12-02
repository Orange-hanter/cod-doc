"""ASI-007 (RFC 37 §19.1): прямой вызов LLM в services/ и api/ — только через `llm_gateway`.

Вторая линия приватности (маска и `llm-ignore` в шлюзе) обходится, если новый код создаёт
клиента сам. AST-обход `cod_doc/services/**` и `cod_doc/api/**` считает нарушения:

1. вызов `OpenAI`/`AsyncOpenAI`/`Anthropic`/`AsyncAnthropic`;
2. цепочка `….chat.completions.create(…)` / `….messages.create(…)`;
3. `.chat(…)` с ≥ 2 позиционными аргументами или ключами `model=` и `max_tokens=`, любой `.stream_chat(…)`
   (`LLMAdapter.chat`);
4. только в `api/`: импорт `_call_lite_raw`, `call_lite`, `improve_text*`, `_chat_json`,
   `_call_rewrite` — presentation зовёт LLM-хелперы мимо сервиса.

Правила 1–3 считаются по функциям (клиент и его `create` в одной функции — одно
нарушение), правило 4 — по импортам. Разрешён только `services/llm_gateway.py`.
Гейт ничего не чинит. `RATCHET` может только уменьшаться.

Вне проверки: `cod_doc/agent/` (оркестратор, адаптеры) и `cod_doc/core/embeddings/`
(эмбеддинги — отдельный провайдер, ADO-096/ADR-013; текст в них уходит, но это вне RFC 37).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
GATEWAY = "cod_doc/services/llm_gateway.py"
MIN_REASON_LEN = 20

_CLIENTS = frozenset({"OpenAI", "AsyncOpenAI", "Anthropic", "AsyncAnthropic"})
_SDK_CHAINS = (("chat", "completions"), ("messages",))
_API_HELPERS = re.compile(r"^(_call_lite_raw|call_lite|improve_text\w*|_chat_json|_call_rewrite)$")
_TASK_REF = re.compile(r"ASI-\d+")
_MIN_ADAPTER_POSITIONAL = 2

#: путь от корня репо → (сколько нарушений осталось, причина + задача перевода)
RATCHET: dict[str, tuple[int, str]] = {
    "cod_doc/services/ai_text.py": (
        2,
        "improve_text/suggest_doc_meta до перевода на шлюз (call_lite снят ASI-008, "
        "expand_doc_sections удалён ASI-062)",
    ),
    "cod_doc/services/ai_generate.py": (
        1,
        "_chat_json: генерация документов и задач, перевод — вместе с ASI-062…ASI-063",
    ),
    "cod_doc/api/web/pages/stories.py": (
        1,
        "страница зовёт ai_text._call_lite_raw напрямую — перевод на сервис, ASI-062…ASI-063",
    ),
    "cod_doc/api/web/pages/tasks.py": (
        1,
        "страница зовёт ai_text._call_lite_raw напрямую — перевод на сервис, ASI-062…ASI-063",
    ),
}


def _name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else None


def _chain(node: ast.expr) -> tuple[str, ...]:
    """`a.b.c` → ('a', 'b', 'c')."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return tuple(reversed(parts))


def _is_direct_call(call: ast.Call) -> bool:
    func = call.func
    if _name(func) in _CLIENTS:
        return True
    if not isinstance(func, ast.Attribute):
        return False
    if func.attr == "stream_chat":  # ASI-082: потоковый вызов адаптера
        return True
    chain = _chain(func.value)
    if func.attr == "create":
        return any(chain[-len(c) :] == c for c in _SDK_CHAINS)
    if func.attr == "chat":
        keys = {kw.arg for kw in call.keywords}
        return len(call.args) >= _MIN_ADAPTER_POSITIONAL or {"model", "max_tokens"} <= keys
    return False


class _Visitor(ast.NodeVisitor):
    def __init__(self, *, is_api: bool) -> None:
        self.is_api = is_api
        self.units: set[str] = set()  # функции с нарушением 1–3
        self.imports = 0
        self._stack: list[str] = ["<module>"]

    def _scope(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._stack.append(f"{node.name}:{node.lineno}")
        self.generic_visit(node)
        self._stack.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = _scope

    def visit_Call(self, node: ast.Call) -> None:
        if _is_direct_call(node):
            # Единица — ближайшая объемлющая функция: два вызова во вложенных функциях
            # одной внешней — две единицы, иначе второй прошёл бы мимо храповика.
            # Цепочка `OpenAI(...)` → `.create(...)` в одной функции — одна единица.
            self.units.add(self._stack[-1])
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if self.is_api:
            self.imports += sum(1 for a in node.names if _API_HELPERS.match(a.name))


def count_violations(source: str, *, is_api: bool) -> int:
    visitor = _Visitor(is_api=is_api)
    visitor.visit(ast.parse(source))
    return len(visitor.units) + visitor.imports


def _scan() -> dict[str, int]:
    found: dict[str, int] = {}
    for sub in ("services", "api"):
        for py in sorted((REPO_ROOT / "cod_doc" / sub).rglob("*.py")):
            rel = py.relative_to(REPO_ROOT).as_posix()
            if rel == GATEWAY:
                continue
            n = count_violations(py.read_text(encoding="utf-8"), is_api=sub == "api")
            if n:
                found[rel] = n
    return found


def test_no_direct_llm_calls_outside_gateway() -> None:
    found = _scan()
    problems = []
    for path, n in found.items():
        allowed = RATCHET.get(path, (0, ""))[0]
        if n > allowed:
            problems.append(
                f"{path}: {n} прямых вызовов LLM, разрешено {allowed} — зови "
                "`llm_gateway.chat`/`chat_sync`"
            )
    assert not problems, "\n".join(problems)


def test_ratchet_has_no_stale_entries() -> None:
    found = _scan()
    stale = [
        f"{path}: в списке {allowed}, в файле {found.get(path, 0)} — уменьши запись (ratchet)"
        for path, (allowed, _reason) in RATCHET.items()
        if found.get(path, 0) < allowed
    ]
    assert not stale, "\n".join(stale)


def test_ratchet_entries_are_justified() -> None:
    bad = [
        path
        for path, (_n, reason) in RATCHET.items()
        if len(reason.strip()) < MIN_REASON_LEN or not _TASK_REF.search(reason)
    ]
    assert not bad, f"нужна причина ≥ {MIN_REASON_LEN} символов и ссылка на задачу ASI-NNN: {bad}"


def test_detector_catches_new_client(tmp_path: Path) -> None:
    mod = tmp_path / "x.py"
    mod.write_text(
        "from openai import OpenAI\n"
        "def f():\n    c = OpenAI(api_key='k')\n    return c.chat.completions.create(model='m')\n"
        "def g(adapter):\n    return adapter.chat(m, t, model='m', max_tokens=5)\n",
        encoding="utf-8",
    )
    assert count_violations(mod.read_text(encoding="utf-8"), is_api=False) == 2
    assert count_violations("def h(): return 1\n", is_api=False) == 0


def test_detector_catches_api_helper_import() -> None:
    src = "def p():\n    from cod_doc.services.ai_text import _call_lite_raw\n"
    assert count_violations(src, is_api=True) == 1
    assert count_violations(src, is_api=False) == 0


def test_gateway_is_the_only_adapter_chat_caller() -> None:
    callers = set()
    for py in (REPO_ROOT / "cod_doc" / "services").rglob("*.py"):
        for node in ast.walk(ast.parse(py.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "chat"
                and len(node.args) >= _MIN_ADAPTER_POSITIONAL
            ):
                callers.add(py.relative_to(REPO_ROOT).as_posix())
    assert callers == {GATEWAY}


def test_detector_catches_stream_chat() -> None:
    """ASI-082: поток идёт той же маской и учётом — `stream_chat(` только в шлюзе."""
    src = "async def f(adapter):\n    return adapter.stream_chat(m, t, model='m', max_tokens=5)\n"
    assert count_violations(src, is_api=False) == 1
