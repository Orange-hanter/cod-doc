"""WUI-037: текстовые токены Ledger читаемы — контраст WCAG AA (≥ 4.5) в обеих темах."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

BASE_CSS = Path(__file__).resolve().parents[2] / "cod_doc" / "static" / "css" / "_base.css"
BLOCKS = {
    "light": '[data-palette="ledger"]:not([data-theme="dark"])',
    "dark": '[data-palette="ledger"][data-theme="dark"]',
}
WCAG_AA = 4.5
TEXT = ("--fg", "--muted", "--muted-strong")
SURFACES = ("--bg", "--bg-alt", "--bg-inset", "--bg-soft")
PAIRS = [(fg, bg) for fg in TEXT for bg in SURFACES] + [("--bar-muted", "--bar")]


def _tokens(theme: str) -> dict[str, str]:
    css = BASE_CSS.read_text(encoding="utf-8")
    body = css.split(BLOCKS[theme] + " {", 1)[1].split("}", 1)[0]
    return dict(re.findall(r"(--[\w-]+):\s*(#[0-9a-fA-F]{6})\s*;", body))


def _luminance(hex_color: str) -> float:
    def channel(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(int(hex_color[i : i + 2], 16) / 255) for i in (1, 3, 5))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_contrast_helper_matches_wcag_reference() -> None:
    assert contrast("#000000", "#ffffff") == pytest.approx(21.0)
    assert contrast("#777777", "#ffffff") == pytest.approx(4.48, abs=0.01)


@pytest.mark.parametrize("theme", BLOCKS)
@pytest.mark.parametrize(("fg", "bg"), PAIRS)
def test_text_token_contrast_is_aa(theme: str, fg: str, bg: str) -> None:
    tokens = _tokens(theme)
    ratio = contrast(tokens[fg], tokens[bg])
    assert ratio >= WCAG_AA, f"{theme} {fg} {tokens[fg]} on {bg} {tokens[bg]}: {ratio:.2f}"
