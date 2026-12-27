"""DEBT-100: генераторы и правка текста отправляют промпт через маску, маска — до обрезки."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from cod_doc.config import Config
from cod_doc.services import ai_generate, ai_text
from tests import _scripted_adapter as sa

if TYPE_CHECKING:
    from collections.abc import Callable

_AWS = "AKIA" + "Q" * 16
_OWN = "ВНУТР-4711"
_REPLY = json.dumps(
    {
        "stories": [],
        "doc_key": "guides/new",
        "title": "Новый",
        "sections": [],
        "master_md": "# Project Master",
        "coverage_tasks": [],
    }
)

#: генератор → (вызов с текстом, предел обрезки или None)
_CALLS: dict[str, tuple[Callable[[str, Config], object], int | None]] = {
    "stories": (lambda t, cfg: ai_generate.generate_stories(t, cfg=cfg), 60_000),
    "doc": (lambda t, cfg: ai_generate.generate_doc_from_sources([("a", t)], cfg=cfg), 6000),
    "master": (
        lambda t, cfg: ai_generate.generate_master_from_folder([("a.md", t)], cfg=cfg),
        2000,
    ),
    "improve": (lambda t, cfg: ai_text.improve_text(t, "", cfg=cfg), None),
    "suggest": (lambda t, cfg: ai_text.suggest_doc_meta(t, cfg=cfg), None),
}


def _cfg() -> Config:
    cfg = Config(llm_adapter="scripted", model="test/model")
    cfg.privacy.mask = [r"ВНУТР-\d+"]
    return cfg


def _sent(name: str, body: str) -> str:
    with sa.scripted_registered(sa.ScriptedAdapter([sa.text(_REPLY)])) as ad:
        _CALLS[name][0](body, _cfg())
    return "\n".join(m["content"] for m in ad.calls[0]["messages"])


@pytest.mark.parametrize("name", _CALLS)
def test_secret_and_own_mask_never_reach_the_model(name: str) -> None:
    sent = _sent(name, f"ключ {_AWS}, номер {_OWN}, остальное")

    assert _AWS not in sent
    assert _OWN not in sent
    assert "[masked:aws_access_key]" in sent
    assert "остальное" in sent


@pytest.mark.parametrize("name", [n for n, (_call, limit) in _CALLS.items() if limit])
def test_secret_on_the_cut_does_not_leak_its_beginning(name: str) -> None:
    limit = _CALLS[name][1]
    assert limit is not None
    filler = "б" * (limit - 11)

    sent = _sent(name, f"{filler} {_AWS} хвост")

    assert filler in sent
    assert "AKIA" not in sent
    assert "хвост" not in sent


def test_generation_keeps_json_mode_and_token_budget() -> None:
    cfg = _cfg()
    with sa.scripted_registered(sa.ScriptedAdapter([sa.text(_REPLY, usage=(7, 3))])) as ad:
        _draft, meta = ai_generate.generate_doc_from_sources(
            [("a", "текст")], cfg=cfg, target_type="guide"
        )

    call = ad.calls[0]
    assert (call["response_format"], call["max_tokens"]) == ("json", cfg.doc_token_budget("guide"))
    assert call["reasoning"] is None
    assert (meta.model, meta.input_tokens, meta.output_tokens) == ("test/model", 7, 3)


def test_invalid_own_mask_stops_the_call() -> None:
    """Маска не собралась — текст не отправляется без неё."""
    cfg = _cfg()
    cfg.privacy.mask = ["("]
    with (
        sa.scripted_registered(sa.ScriptedAdapter([sa.text(_REPLY)])) as ad,
        pytest.raises(ai_text.AIBackendError, match="маски"),
    ):
        ai_text.improve_text("текст", "", cfg=cfg)
    assert ad.calls == []
