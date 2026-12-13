"""Кит Ledger: каталог рендерится, у каждого класса кита есть правило.

Макросы — `cod_doc/templates/web/_ui/ledger.html`, стили —
`cod_doc/static/css/_ledger.css`. Тот же урок, что ADO-133 (классы `adr-*`
полгода жили без правил): класс `l-*` в шаблоне без правила в CSS — это
компонент, нарисованный браузерным дефолтом.
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2] / "cod_doc"
# Первый сегмент — буквы: «L-2» из прозы шаблонов (уровни контекста) не класс.
_CLASS = re.compile(r"(?<![\w-])l-[a-z][a-z0-9]*(?:-[a-z0-9]+)*(?![\w-])")


def _client() -> TestClient:
    from cod_doc.api.server import app

    return TestClient(app)


def test_kit_page_renders_every_section() -> None:
    with _client() as client:
        r = client.get("/ui/kit")
    assert r.status_code == 200
    body = r.text
    for marker in (
        'class="l-page-header"',
        "l-btn l-btn-primary",
        "l-tag l-tag-signal",
        'class="l-group"',
        "data-filter-group",
        "Показать ещё 5 из 8",
        "l-banner l-banner-warn",
        'class="l-empty"',
        "l-page-title-long",
        'class="l-input"',
        'class="l-select"',
    ):
        assert marker in body, marker
    # Длинный narrative режется по строкам, а не по символам: текст целиком в DOM.
    assert "сохранить переписку как доказательство для арбитража" in body


def test_ledger_is_default_palette() -> None:
    with _client() as client:
        r = client.get("/ui/kit")
    assert '<html lang="ru" data-theme="light" data-palette="ledger">' in r.text
    assert "css/_ledger.css" in r.text


def test_palette_switch_is_gone() -> None:
    """ADR-022 D1: палитра одна — ни кнопки, ни чтения сохранённой палитры."""
    with _client() as client:
        r = client.get("/ui/kit")
    assert "palette-toggle" not in r.text
    assert "cod-doc-palette" not in r.text
    css = (ROOT / "static" / "css" / "_base.css").read_text(encoding="utf-8")
    assert '[data-palette="soft"]' not in css


def test_pt_serif_is_self_hosted() -> None:
    """ADR-022 D2: каждый url() шрифта в _base.css отдаётся из /static."""
    css = (ROOT / "static" / "css" / "_base.css").read_text(encoding="utf-8")
    urls = re.findall(r'url\("\.\./(fonts/[^"]+\.woff2)"\)', css)
    assert len(urls) == 4, urls  # 400/700 × latin/cyrillic
    assert '--font-display: "PT Serif"' in css
    with _client() as client:
        for rel in urls:
            r = client.get(f"/static/{rel}")
            assert r.status_code == 200, rel
            assert r.content[:4] == b"wOF2", rel


def test_every_kit_class_in_templates_has_a_rule() -> None:
    css = (ROOT / "static" / "css" / "_ledger.css").read_text(encoding="utf-8")
    styled = set(_CLASS.findall(css))
    used: set[str] = set()
    for tpl in (ROOT / "templates" / "web").rglob("*.html"):
        used |= set(_CLASS.findall(tpl.read_text(encoding="utf-8")))
    unstyled = sorted(used - styled)
    assert not unstyled, f"классы кита без правила в _ledger.css: {unstyled}"


def test_row_and_button_attrs_are_escaped() -> None:
    """Доп. атрибуты идут словарём через xmlattr, а не строкой под `| safe`.

    Значение из БД (story_id, заголовок) в строке-атрибуте закрыло бы кавычку
    и вставило разметку — XSS через любое поле, которое пишет MCP-поверхность.
    """
    from cod_doc.api.web.templates_env import templates

    evil = '"><script>alert(1)</script>'
    tpl = templates.env.from_string(
        '{% import "_ui/ledger.html" as ui %}'
        '{% call ui.row(id=v, href="/x/" ~ v, title=v, attrs={"data-story-id": v}) %}body{% endcall %}'
        '{{ ui.button("b", attrs={"data-x": v}) }}'
    )
    html = tpl.render(v=evil)
    assert "<script>" not in html
    assert 'data-story-id="&#34;&gt;&lt;script&gt;' in html


def test_tone_modifiers_are_styled() -> None:
    """Тоны собираются конкатенацией (`"l-tag-" ~ tone`) — сканер их не видит."""
    css = (ROOT / "static" / "css" / "_ledger.css").read_text(encoding="utf-8")
    for tone in ("signal", "warn", "info", "ok", "neutral"):
        assert f".l-tag-{tone}" in css
    for tone in ("signal", "warn", "info", "ok"):
        assert f".l-banner-{tone}" in css
    for kind in ("primary", "secondary", "signal", "ghost", "danger"):
        assert f".l-btn-{kind}" in css


def _render(src: str, **ctx: object) -> str:
    from cod_doc.api.web.templates_env import templates

    return templates.env.from_string('{% import "_ui/ledger.html" as ui %}' + src).render(**ctx)


def test_kit_page_renders_assist_inputs() -> None:
    with _client() as client:
        r = client.get("/ui/kit")
    body = r.text
    for marker in (
        'class="l-side-panel"',
        'role="complementary"',
        'class="l-segmented"',
        "l-chip-remove",
        'class="l-composer"',
        'id="side-panel"',
    ):
        assert marker in body, marker


def test_chip_and_segmented_escape_values() -> None:
    evil = '"><script>alert(1)</script>'
    html = _render(
        '{{ ui.chip(v, removable=True, remove_attrs={"hx-post": v}) }}'
        '{{ ui.segmented("m", [(v, v, None), ("b", "B", v)], v, label=v) }}'
        '{{ ui.side_panel("p", v) }}'
        '{{ ui.composer(v, v, [(v, v, None)], v, disabled_reason=v, hidden_fields={"k": v}) }}',
        v=evil,
    )
    assert "<script>" not in html
    assert 'hx-post="&#34;&gt;&lt;script&gt;' in html


def test_segmented_disabled_and_composer_disabled() -> None:
    seg = _render('{{ ui.segmented("m", [("a","A",None),("g","G","нужен уровень write")], "a") }}')
    assert 'value="a" checked' in seg
    assert 'title="нужен уровень write"' in seg
    assert seg.count("disabled") == 1
    on = _render(
        '{{ ui.composer("/x", "ph", [("a","A",None)], "a", hidden_fields={"sid": "s1"}) }}'
    )
    assert 'type="hidden" name="sid" value="s1"' in on
    assert "<textarea" in on and "disabled" not in on
    off = _render(
        '{{ ui.composer("/x", "ph", [("a","A",None)], "a", disabled_reason="нет прав") }}'
    )
    assert "<textarea" in off and "l-banner-warn" in off and "нет прав" in off
    assert (
        '<textarea class="l-composer-input" name="text" rows="3" placeholder="ph" disabled' in off
    )
    closed = _render('{% call ui.side_panel("p", "T") %}x{% endcall %}')
    assert " hidden" in closed
    assert " hidden" not in _render('{% call ui.side_panel("p", "T", open=True) %}x{% endcall %}')


def test_kit_page_renders_assist_thread() -> None:
    with _client() as client:
        r = client.get("/ui/kit")
    body = r.text
    for marker in (
        'class="l-msg',
        "l-msg-unconfirmed",
        'class="l-cite"',
        'class="l-choice"',
        'class="l-diff-card',
        "l-diff-add",
        "l-diff-del",
        'id="assist-thread"',
    ):
        assert marker in body, marker


def test_diff_card_states() -> None:
    lines = [
        {"kind": "del", "text": "-old"},
        {"kind": "add", "text": "+new"},
        {"kind": "ctx", "text": " c"},
    ]
    seen = set()
    for state in ("pending", "applied", "denied", "expired", "superseded"):
        html = _render(
            '{% call ui.diff_card("T", lines, state=state, dropped=["блок X"],'
            ' author_note="ревизия будет от human:я") %}'
            '<button class="act">Принять</button>{% endcall %}',
            lines=lines,
            state=state,
        )
        assert f"l-diff-card-{state}" in html
        assert ('class="act"' in html) == (state == "pending"), state
        assert "l-diff-add" in html and "l-diff-del" in html and "l-diff-ctx" in html
        assert "Не вошло: нет подтверждения" in html and "блок X" in html
        assert "human:я" in html
        seen.add(html.split('class="l-diff-card ')[1].split('"')[0])
    assert len(seen) == 5


def test_thread_message_unconfirmed_and_escaping() -> None:
    from datetime import UTC, datetime

    evil = '"><script>alert(1)</script>'
    blocks = [
        {"html": "<p>ok</p>", "confirmed": True, "cites": []},
        {
            "html": "<p>x</p>",
            "confirmed": False,
            "cites": [{"id": "E3", "ref": evil, "revision": evil, "href": "/t/1"}],
        },
    ]
    html = _render(
        '{{ ui.thread_message("agent", evil, at, blocks, seq=4) }}'
        '{{ ui.choice_group("c", [(evil, evil)], free_name="f") }}'
        '{{ ui.diff_card(evil, [{"kind": "add", "text": evil}], basis=[evil]) }}',
        at=datetime.now(UTC),
        blocks=blocks,
        evil=evil,
    )
    assert "<script>" not in html
    assert html.count("l-msg-unconfirmed") == 1
    assert "не подтверждено" in html
    assert 'id="assist-msg-4"' in html and "<p>ok</p>" in html
    assert 'class="l-cite"' in html and "E3" in html
    assert 'name="f"' in html and "Ответить" in html


def test_btn_primary_is_ink_not_accent() -> None:
    """ADR-022: синих кнопок нет — .btn-primary красится чернилами, как .l-btn-primary."""
    css = (ROOT / "static" / "css" / "_components.css").read_text(encoding="utf-8")
    rule = re.search(r"\.btn-primary \{([^}]*)\}", css)
    assert rule is not None
    assert "var(--ink)" in rule.group(1)
    assert "--accent" not in rule.group(1)
