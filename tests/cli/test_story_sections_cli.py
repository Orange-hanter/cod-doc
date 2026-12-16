"""ADO-143 / ADO-145: CLI-поверхность секций и флага ``met``.

Сервисы покрыты в tests/services/test_story_sections.py и test_story_crud.py —
здесь проверяем именно то, что раньше отсутствовало как поверхность: до этих
команд ``set_criterion_met`` не имел ни одного вызывающего.
"""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from cod_doc.cli import main
from cod_doc.config import Config
from cod_doc.infra.db import db_for_entry, transactional
from cod_doc.services import story_service
from cod_doc.services.project_lookup import require_project_id

PROJECT = "sp"
NARRATIVE = "Как управляющий, я хочу алёрты, чтобы не ловить стоп-листы"


def _init_project(tmp_path: Path) -> CliRunner:
    runner = CliRunner()
    root = tmp_path / PROJECT
    root.mkdir()
    result = runner.invoke(main, ["project", "add", str(root), "--name", PROJECT])
    assert result.exit_code == 0, result.output
    return runner


def _read(story_id: str):  # type: ignore[no-untyped-def]
    entry = Config.load().get_project(PROJECT)
    assert entry is not None
    factory, engine = db_for_entry(entry)
    try:
        with transactional(factory) as session:
            project_id = require_project_id(session, PROJECT)
            story = story_service.get(session, story_id, project_id=project_id)
            acceptance = story_service.list_acceptance(session, story_id, project_id=project_id)
            return story, acceptance
    finally:
        engine.dispose()


def _make_story(runner: CliRunner, story_id: str = "US-001", *args: str) -> None:
    # Роль заводится при первой истории проекта; повтор отвергается как занятое имя.
    runner.invoke(main, ["persona", "create", "manager", "--title", "Управляющий", "-p", PROJECT])
    result = runner.invoke(
        main,
        [
            "story", "create", "-p", PROJECT,
            "--id", story_id,
            "--acted-by", "manager",
            "--narrative", NARRATIVE,
            "--priority", "high",
            *args,
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output


def test_section_add_and_set_section(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    r = runner.invoke(
        main, ["story", "section", "add", "module-1", "Управление запасами", "-p", PROJECT]
    )
    assert r.exit_code == 0, r.output

    _make_story(runner)
    r = runner.invoke(main, ["story", "set-section", "US-001", "module-1", "-p", PROJECT])
    assert r.exit_code == 0, r.output

    story, _ = _read("US-001")
    assert story is not None
    assert story.section_id is not None


def test_section_add_rejects_unsafe_key(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    r = runner.invoke(main, ["story", "section", "add", "Модуль 1", "Кириллица", "-p", PROJECT])
    assert r.exit_code == 1
    assert "lowercase" in r.output


def test_set_section_unknown_key_fails_with_hint(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    _make_story(runner)
    r = runner.invoke(main, ["story", "set-section", "US-001", "nope", "-p", PROJECT])
    assert r.exit_code == 1
    assert "not found" in r.output


def test_set_section_clear_detaches(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    runner.invoke(main, ["story", "section", "add", "module-1", "Запасы", "-p", PROJECT])
    _make_story(runner)
    runner.invoke(main, ["story", "set-section", "US-001", "module-1", "-p", PROJECT])

    r = runner.invoke(main, ["story", "set-section", "US-001", "--clear", "-p", PROJECT])
    assert r.exit_code == 0, r.output
    story, _ = _read("US-001")
    assert story is not None
    assert story.section_id is None


def test_set_section_rejects_clear_with_key(tmp_path: Path) -> None:
    """Противоречивое намерение — ошибка, а не тихая отвязка."""
    runner = _init_project(tmp_path)
    runner.invoke(main, ["story", "section", "add", "module-1", "Запасы", "-p", PROJECT])
    _make_story(runner)
    runner.invoke(main, ["story", "set-section", "US-001", "module-1", "-p", PROJECT])

    r = runner.invoke(
        main, ["story", "set-section", "US-001", "module-1", "--clear", "-p", PROJECT]
    )
    assert r.exit_code == 1
    assert "конфликтует" in r.output

    story, _ = _read("US-001")
    assert story is not None
    assert story.section_id is not None, "привязка не должна была слететь"


def test_create_with_section_option(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    runner.invoke(main, ["story", "section", "add", "module-1", "Запасы", "-p", PROJECT])
    _make_story(runner, "US-002", "--section", "module-1")

    story, _ = _read("US-002")
    assert story is not None
    assert story.section_id is not None


def test_set_criterion_flips_met(tmp_path: Path) -> None:
    """Ветка, которая до ADO-145 была недостижима ниоткуда."""
    runner = _init_project(tmp_path)
    _make_story(runner, "US-001", "-a", "Первый критерий")

    _, acceptance = _read("US-001")
    assert acceptance[0].met is False

    r = runner.invoke(main, ["story", "set-criterion", "US-001", "0", "-p", PROJECT])
    assert r.exit_code == 0, r.output
    _, acceptance = _read("US-001")
    assert acceptance[0].met is True

    r = runner.invoke(main, ["story", "set-criterion", "US-001", "0", "--not-met", "-p", PROJECT])
    assert r.exit_code == 0, r.output
    _, acceptance = _read("US-001")
    assert acceptance[0].met is False


def test_set_criterion_unknown_position_fails(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    _make_story(runner, "US-001", "-a", "Единственный")
    r = runner.invoke(main, ["story", "set-criterion", "US-001", "7", "-p", PROJECT])
    assert r.exit_code == 1
    assert "position 7" in r.output


def test_update_and_remove_criterion_print_text_verbatim(tmp_path: Path) -> None:
    """Текст критерия — данные: квадратные скобки не съедаются разметкой rich."""
    runner = _init_project(tmp_path)
    _make_story(runner, "US-001", "-a", "Первый", "-a", "Второй")
    text = "Ответ [bold]200[/bold] и [link=https://x.example]ссылка[/link]"

    r = runner.invoke(
        main, ["story", "update-criterion", "US-001", "1", text, "-p", PROJECT], color=False
    )
    assert r.exit_code == 0, r.output
    assert text in r.output
    _, acceptance = _read("US-001")
    assert [(a.position, a.criterion) for a in acceptance] == [(0, "Первый"), (1, text)]

    r = runner.invoke(main, ["story", "remove-criterion", "US-001", "1", "-p", PROJECT])
    assert r.exit_code == 0, r.output
    assert text in r.output
    _, acceptance = _read("US-001")
    assert [a.position for a in acceptance] == [0]

    r = runner.invoke(main, ["story", "remove-criterion", "US-001", "1", "-p", PROJECT])
    assert r.exit_code == 1
    assert "position 1" in r.output


def test_criterion_errors_print_story_id_verbatim(tmp_path: Path) -> None:
    runner = _init_project(tmp_path)
    bad = "US-[bold]9[/bold]"
    for args in (["update-criterion", bad, "0", "x"], ["remove-criterion", bad, "0"]):
        r = runner.invoke(main, ["story", *args, "-p", PROJECT])
        assert r.exit_code == 1
        assert f"Story '{bad}' not found." in r.output


def test_story_show_resolves_section_pointwise() -> None:
    """ADO-159: `story show` берёт секцию точечно, а не выгрузкой всего проекта.

    Анти-дрейф по исходнику, а не по поведению: обе формы — и пачечная, и
    точечная — выводят на экран одно и то же, поэтому поведенческим тестом
    подмену не поймать. Первая попытка закрыть этот пункт как раз и заменила
    линейный перебор с ``break`` на словарь ``sections_by_id``: строк
    читается столько же, а по выводу разницы нет.
    """
    source = (
        Path(__file__).resolve().parents[2] / "cod_doc" / "cli" / "story" / "cmd_show.py"
    ).read_text(encoding="utf-8")

    assert "get_section_by_id" in source, "story show больше не читает секцию точечно"
    assert "sections_by_id" not in source, (
        "story show снова выгружает все секции проекта ради одной — "
        "зови story_service.get_section_by_id"
    )
    assert "list_sections" not in source, "story show снова перебирает список секций"


def test_section_update_show_merge_delete(tmp_path: Path) -> None:
    """COR-030: границы, слияние и удаление модуля из терминала."""
    runner = _init_project(tmp_path)

    def run(*args: str, code: int = 0) -> str:
        r = runner.invoke(main, ["story", "section", *args, "-p", PROJECT])
        assert r.exit_code == code, r.output
        return r.output

    run("add", "stock", "Запасы", "--responsibility", "Остатки", "--out-of-scope", "Закупки")
    run("add", "supply", "Снабжение")
    _make_story(runner, "US-001", "--section", "stock")

    run("update", "stock", "--out-of-scope", "", "--title", "Склад")
    shown = json.loads(run("show", "stock", "--json"))
    assert (shown["title"], shown["responsibility"], shown["out_of_scope"]) == (
        "Склад",
        "Остатки",
        None,
    )
    assert shown["story_ids"] == ["US-001"]
    assert json.loads(run("list", "--json"))[0]["responsibility"] == "Остатки"

    assert "1 stories" in run("delete", "stock", code=1)
    assert "nope" in run("update", "supply", "--spec-doc", "nope", code=1)
    assert "not found" in run("show", "nope", code=1)

    merged = json.loads(run("merge", "stock", "supply", "--json"))
    assert merged["moved_story_ids"] == ["US-001"]
    assert merged["source"]["responsibility"] == "Остатки"
    run("update", "supply", "--responsibility", "Закупки")
    assert "1 stories" in run("delete", "supply", code=1)
    run("add", "empty", "Пусто")
    run("delete", "empty")
    assert [s["key"] for s in json.loads(run("list", "--json"))] == ["supply", None]
