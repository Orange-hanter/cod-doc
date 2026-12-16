"""IDE-009: `plan stream ensure` заводит план и секцию модуля; повтор — тот же ответ."""

from __future__ import annotations

from typing import TYPE_CHECKING

from cod_doc.cli import main
from tests.cli.test_story_sections_cli import PROJECT, _init_project

if TYPE_CHECKING:
    from pathlib import Path


def test_ensure_plan_and_module_section(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)

    def run(*args: str) -> tuple[int, str]:
        result = runner.invoke(main, [*args, "-p", PROJECT])
        return result.exit_code, result.output

    ensure = ("plan", "stream", "ensure")
    assert run(*ensure) == (0, "stream\n")
    code, out = run(*ensure, "--module", "stock")
    assert code == 1
    assert "module 'stock' not found" in out
    assert run("story", "section", "add", "stock", "Запасы")[0] == 0
    for _ in range(2):
        assert run(*ensure, "--module", "stock") == (0, "stream:A Запасы\n")
