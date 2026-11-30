"""ASI-023: ассистент не пишет сам (RFC 37 §19.1) — AST-гейт по ``assist_service/**``.

Сервисы-владельцы импортировать можно (read-тулы читают через них), звать их мутации —
нет: изменение доходит до данных только предложением через ``approval_service``.
Запрещённые имена берутся из спецификаций гейтов паритета, а не пишутся руками: новая
мутация сервиса попадает под запрет сама.
"""

from __future__ import annotations

import ast

from . import (
    _surface_parity,
    test_adr_mutation_surface_parity,
    test_adr_topic_mutation_surface_parity,
    test_doc_mutation_surface_parity,
    test_plan_mutation_surface_parity,
    test_question_mutation_surface_parity,
    test_relation_mutation_surface_parity,
    test_task_mutation_surface_parity,
)

ASSIST_DIR = _surface_parity.SERVICES_DIR / "assist_service"
FILES = sorted(p for p in ASSIST_DIR.rglob("*.py") if "__pycache__" not in p.parts)
OWNER_SPECS = (
    *test_task_mutation_surface_parity.SPECS,
    *test_doc_mutation_surface_parity.SPECS,
    test_plan_mutation_surface_parity.SPEC,
    test_adr_mutation_surface_parity.SPEC,
    test_adr_topic_mutation_surface_parity.SPEC,
    test_question_mutation_surface_parity.SPEC,
    test_relation_mutation_surface_parity.SPEC,
)
#: Кому можно писать события через ``activity_service``: файл → причина.
ACTIVITY_IMPORTERS = {
    "audit.py": "единственная точка эмита assist.* от agent:assist",
    "policy.py": "assist.policy_changed от человека-admin: смена уровня, не действие ассистента",
}
SESSION_WRITERS = {"store.py"}
_SESSION_NAMES = frozenset({"session", "s"})
_SESSION_WRITES = frozenset({"add", "add_all", "delete", "merge"})
_ACTIVITY = _surface_parity.ServiceSpec("activity_service", frozenset(), frozenset())
_EMITTERS = frozenset(c.rpartition(".")[2] for c in _surface_parity.AUDIT_WRITE_CALLS)


def _session_writes(source: str) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _SESSION_WRITES
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in _SESSION_NAMES
    ]


def test_no_owner_mutation_is_called() -> None:
    assert (ASSIST_DIR / "loop.py") in FILES
    for spec in OWNER_SPECS:
        banned = _surface_parity.discovered_mutations(spec)
        assert banned, spec.name
        used = {f.name: _surface_parity._members_used(f, spec) & banned for f in FILES}
        assert not any(used.values()), (spec.name, used)


def test_banned_names_cover_the_known_mutations() -> None:
    """Смоук на детектор: мутации из RFC 37 §19.1 действительно под запретом."""
    banned = {s.name: _surface_parity.discovered_mutations(s) for s in OWNER_SPECS}
    assert "patch_section" in banned["doc_service"]
    assert {"update", "resolve"} <= banned["question_service"]
    assert {"create", "update_status"} <= banned["task_service"]
    assert {"create", "update"} <= banned["adr_service"]
    assert "relate" in banned["relation_service"]


def test_activity_events_only_through_audit() -> None:
    # читать журнал можно (тул activity_list), писать — только из перечисленных файлов
    users = {f.name for f in FILES if _surface_parity._members_used(f, _ACTIVITY) & _EMITTERS}
    assert users == set(ACTIVITY_IMPORTERS)
    assert all(len(r) >= _surface_parity.MIN_REASON_LEN for r in ACTIVITY_IMPORTERS.values())


def test_session_writes_only_in_store() -> None:
    writers = {f.name for f in FILES if _session_writes(f.read_text(encoding="utf-8"))}
    assert writers == SESSION_WRITERS


def test_detectors_catch_a_violation() -> None:
    assert _session_writes("def f(s):\n    s.add(1)\n    seen = set()\n    seen.add(2)\n") == [2]
    spec = test_doc_mutation_surface_parity.SPEC
    # детектор видит обращения файла к сервису-владельцу (чтение разрешено)
    assert "get" in _surface_parity._members_used(ASSIST_DIR / "read_tools.py", spec)
