"""WUI-033: иконки — компонент кита `ui.icon`, а не символы шрифта.

Глифы-пиктограммы («⌕», «✦», «✕», «‹ ›», стрелки) рисовались тем шрифтом,
который попался браузеру: разная высота, разная толщина, а скринридер читал
«галочка». Набор один — словарь `ICONS` в `_ui/ledger.html`.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from fastapi.testclient import TestClient
from jinja2 import nodes

from cod_doc.api.web.templates_env import TEMPLATES_DIR, templates
from tests._json import as_json

if TYPE_CHECKING:
    from pathlib import Path

# Символы, которые WUI-033 заменил иконками.
REPLACED_GLYPHS = "✦⌕‹›↳✕✓↑↓←→⌄⌃"

# (шаблон, фрагмент строки) → почему символ остаётся. Список только сокращается.
ALLOWLIST: dict[tuple[str, str], str] = {
    ("project/story_show.html", "заменён → {{ a.superseded_by }}"): (
        "запись «A заменён → B» — нотация связи в тексте, не кнопка и не значок"
    ),
    ("project/scenario_show.html", "<code>{{ l.relation }}</code> →"): (
        "тройка «relation → цель» — нотация ссылки"
    ),
    ("project/assist_settings.html", '"узел" }} → {{ v'): (
        "diff настройки «было → стало» в журнале"
    ),
    ("project/docs_list.html", "frontmatter ↓ → fields"): (
        "справка об импорте: схема «часть файла → поле БД»"
    ),
    ("project/docs_list.html", "→ preamble"): "та же справка об импорте",
    ("_frag/roadmap_chart.html", "↑ подтянута вперёд"): (
        "легенда к метке задачи на графике: метку «↑» рисует "
        "api/web/roadmap_chart.py (_MARKS), её замена — правка вне шаблонов"
    ),
}

_COMMENT = re.compile(r"\{#.*?#\}", re.S)
_KBD = re.compile(r"<kbd\b[^>]*>.*?</kbd>", re.S)


def _templates() -> list[Path]:
    return sorted(TEMPLATES_DIR.rglob("*.html"))


def _rel(path: Path) -> str:
    return path.relative_to(TEMPLATES_DIR).as_posix()


def test_no_glyph_icons_outside_kbd() -> None:
    """⌘K / ↑↓ в <kbd> — подписи клавиш; Jinja-комментарии — проза для людей."""
    offenders = []
    for path in _templates():
        rel = _rel(path)
        text = _KBD.sub("", _COMMENT.sub(lambda m: "\n" * m.group().count("\n"), path.read_text()))
        for n, line in enumerate(text.splitlines(), 1):
            if not any(g in line for g in REPLACED_GLYPHS):
                continue
            if any(rel == f and frag in line for f, frag in ALLOWLIST):
                continue
            offenders.append(f"{rel}:{n}: {line.strip()}")
    assert not offenders, "глиф вместо ui.icon:\n" + "\n".join(offenders)


def test_allowlist_entries_still_match() -> None:
    """Запись allowlist без совпадения — мёртвая: её надо удалить."""
    for (rel, frag), _why in ALLOWLIST.items():
        assert frag in (TEMPLATES_DIR / rel).read_text(), (rel, frag)


def _icon_names(arg: nodes.Expr) -> list[str] | None:
    """Имена из литерала или `"a" if … else "b"`; None — имя вычисляется."""
    if isinstance(arg, nodes.Const) and isinstance(arg.value, str):
        return [arg.value]
    if isinstance(arg, nodes.CondExpr) and arg.expr2 is not None:
        a, b = _icon_names(arg.expr1), _icon_names(arg.expr2)
        return None if a is None or b is None else a + b
    return None


def test_every_used_icon_exists() -> None:
    icons = set(as_json(templates.env.get_template("_ui/ledger.html").module).ICONS)
    missing, dynamic, used = [], [], set()
    for path in _templates():
        rel = _rel(path)
        for call in templates.env.parse(path.read_text()).find_all(nodes.Call):
            fn = call.node
            is_icon = (isinstance(fn, nodes.Getattr) and fn.attr == "icon") or (
                rel == "_ui/ledger.html" and isinstance(fn, nodes.Name) and fn.name == "icon"
            )
            if not is_icon or not call.args:
                continue
            names = _icon_names(call.args[0])
            if names is None:
                dynamic.append(rel)
                continue
            used.update(names)
            missing += [f"{rel}: {n}" for n in names if n not in icons]
    assert not missing, missing
    # Имя-переменная ускользает от проверки выше; законна только витрина кита.
    assert set(dynamic) == {"ui_kit.html"}, dynamic
    assert {"search", "sparkles", "sun", "moon", "plus", "chevron-left"} <= used


def test_icon_macro_accessibility() -> None:
    ui = templates.env.get_template("_ui/ledger.html").module
    deco = str(as_json(ui).icon("search"))
    assert 'aria-hidden="true"' in deco
    assert "role=" not in deco
    assert 'viewBox="0 0 24 24"' in deco
    assert 'stroke="currentColor"' in deco
    named = str(as_json(ui).icon("x", 14, label="Закрыть <b>"))
    assert 'role="img"' in named
    assert "<title>Закрыть &lt;b&gt;</title>" in named
    assert "aria-hidden" not in named
    assert 'width="14"' in named


def test_kit_shows_every_icon_and_topbar_uses_it() -> None:
    from cod_doc.api.server import app

    with TestClient(app) as client:
        body = client.get("/ui/kit").text
    for name in as_json(templates.env.get_template("_ui/ledger.html").module).ICONS:
        assert f"<code>{name}</code>" in body, name
    topbar = body.split('<header class="topbar">', 1)[1].split("</header>", 1)[0]
    assert topbar.count('class="l-icon"') >= 3  # поиск, тема светлая/тёмная
    assert not any(g in topbar.replace("⌘K", "") for g in REPLACED_GLYPHS)


def test_icon_paths_are_lucide_licensed() -> None:
    lic = TEMPLATES_DIR.parents[1] / "static" / "icons" / "LICENSE-lucide.txt"
    assert "ISC License" in lic.read_text()
