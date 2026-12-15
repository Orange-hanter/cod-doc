"""Живой список моделей: разбор ответов провайдеров, ключ, снимок, группы."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from cod_doc.config import Config
from cod_doc.services import model_catalog
from cod_doc.services import model_catalog_live as live

OPENROUTER = "https://openrouter.ai/api/v1"
OLLAMA = "https://ollama.com/v1"


def _row(model_id: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": model_id,
        "name": model_id,
        "context_length": 200_000,
        "architecture": {"output_modalities": ["text"]},
        "pricing": {"prompt": "0.000003", "completion": "0.000015"},
        "supported_parameters": ["tools"],
        **extra,
    }


@pytest.fixture
def provider_api(monkeypatch: pytest.MonkeyPatch):
    """Подменяет httpx.get; отдаёт список сделанных запросов."""
    calls: list[dict[str, Any]] = []
    state: dict[str, Any] = {"status": 200, "json": {"data": []}}

    def fake_get(url: str, **kwargs: Any) -> httpx.Response:
        calls.append({"url": url, **kwargs})
        if "raise" in state:
            raise state["raise"]
        return httpx.Response(
            state["status"], json=state["json"], request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(httpx, "get", fake_get)
    return state, calls


def test_openrouter_keeps_only_chat_models(provider_api) -> None:
    state, calls = provider_api
    state["json"] = {
        "data": [
            _row("a/chat", top_provider={"max_completion_tokens": 64_000}),
            _row("a/chat:batch"),
            _row("a/painter", architecture={"output_modalities": ["image", "text"]}),
            _row("a/router", pricing={"prompt": "-1", "completion": "-1"}),
            _row("a/mute", supported_parameters=[], reasoning={"mandatory": True}),
        ]
    }
    result = live.refresh(OPENROUTER + "/")
    by_id = {m.model_id: m for m in result.snapshot.models}
    assert set(by_id) == {"a/chat", "a/router", "a/mute"}
    assert by_id["a/chat"].label == "a/chat — 200K ctx · $3/$15 per 1M tok"
    assert by_id["a/chat"].notes == "Выход до 64K."
    assert by_id["a/router"].label == "a/router"
    assert "Без вызова инструментов" in by_id["a/mute"].notes
    assert "Рассуждения не отключаются" in by_id["a/mute"].notes
    assert calls[0]["url"] == f"{OPENROUTER}/models"
    assert "Authorization" not in calls[0]["headers"]


def test_diff_is_against_curated_then_against_previous(provider_api) -> None:
    state, _ = provider_api
    state["json"] = {"data": [{"id": "glm-5.3"}, {"id": "brand-new"}]}
    first = live.refresh(OLLAMA)
    assert first.added == ("brand-new",)
    assert "kimi-k3" in first.removed
    state["json"] = {"data": [{"id": "glm-5.3"}]}
    second = live.refresh(OLLAMA)
    assert (second.added, second.removed) == ((), ("brand-new",))


def test_anthropic_auth_header_and_gemini_prefix(provider_api) -> None:
    state, calls = provider_api
    state["json"] = {"data": [{"id": "claude-x", "display_name": "Claude X"}]}
    result = live.refresh("https://api.anthropic.com/v1", "sk-a")
    assert calls[0]["headers"]["x-api-key"] == "sk-a"
    assert "Authorization" not in calls[0]["headers"]
    assert result.snapshot.models[0].label == "Claude X"

    state["json"] = {"data": [{"id": "models/gemini-x"}, {"id": "models/gemini-embedding-1"}]}
    gemini = live.refresh("https://generativelanguage.googleapis.com/v1beta/openai", "k")
    assert [m.model_id for m in gemini.snapshot.models] == ["gemini-x"]


def test_failure_keeps_previous_snapshot_and_hides_key(provider_api) -> None:
    state, _ = provider_api
    state["json"] = {"data": [{"id": "glm-5.3"}]}
    live.refresh(OLLAMA)
    before = live.load(OLLAMA)
    state["status"] = 401
    with pytest.raises(live.ModelListError, match="ключ не подошёл") as exc:
        live.refresh(OLLAMA, "sk-secret")
    assert "sk-secret" not in str(exc.value)
    state.update(status=200, json={"data": []})
    with pytest.raises(live.ModelListError, match="чат-моделей"):
        live.refresh(OLLAMA)
    state["raise"] = httpx.ConnectTimeout("slow")
    with pytest.raises(live.ModelListError, match="нет ответа"):
        live.refresh(OLLAMA)
    assert live.load(OLLAMA) == before


@pytest.mark.parametrize("url", ["", "file:///etc/passwd", "ollama.com/v1"])
def test_bad_address_is_rejected_without_request(provider_api, url: str) -> None:
    _, calls = provider_api
    with pytest.raises(live.ModelListError):
        live.refresh(url)
    assert calls == []


def test_saved_key_goes_only_to_its_own_endpoint() -> None:
    cfg = Config(api_key="sk-or", base_url=OPENROUTER)
    assert live.saved_key_for(cfg, OPENROUTER + "/") == "sk-or"
    assert live.saved_key_for(cfg, OLLAMA) == ""


def test_broken_snapshot_file_reads_as_absent() -> None:
    path = live.snapshot_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{oops", encoding="utf-8")
    assert live.load(OLLAMA) is None


def test_groups_put_surviving_curated_first(provider_api) -> None:
    state, _ = provider_api
    cloud = model_catalog.matching_provider(OLLAMA)
    assert [g.label for g in live.groups(cloud, None)] == ["Ollama Cloud"]
    state["json"] = {"data": [{"id": "gemma4:31b"}, {"id": "glm-5.3"}, {"id": "new"}]}
    snapshot = live.refresh(OLLAMA).snapshot
    top, rest = live.groups(cloud, snapshot)
    assert [m.model_id for m in top.models] == ["glm-5.3", "gemma4:31b"]
    assert top.models[0].label == "GLM 5.3"
    assert [m.model_id for m in rest.models] == ["new"]
    lite_top, lite_rest = live.groups(cloud, snapshot, lite=True)
    assert [m.model_id for m in lite_top.models] == ["gemma4:31b"]
    assert [m.model_id for m in lite_rest.models] == ["glm-5.3", "new"]


def test_has_understands_openrouter_variants_but_not_ollama_tags() -> None:
    snapshot = live.Snapshot(
        "2026-12-15", tuple(model_catalog.SourceModel(i, i) for i in ("a/b", "gemma4"))
    )
    assert snapshot.has("a/b:nitro")
    assert not snapshot.has("gemma4:31b")
