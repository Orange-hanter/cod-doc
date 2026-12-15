"""WEB-060: GET / POST /settings — global config view + form save."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
import yaml
from fastapi.testclient import TestClient

from cod_doc.config import Config

if TYPE_CHECKING:
    from pathlib import Path


@pytest.fixture
def settings_client():
    """Persist a Config to disk so the lifespan loads it on TestClient entry.

    The app lifespan calls Config.load() — pre-setting deps._config in the
    fixture is clobbered. Save first, then let lifespan reload, then access
    the live config via deps.get_config().
    """
    initial = Config(
        api_key="sk-or-secret-12345",
        model="anthropic/claude-3-haiku",
        base_url="https://openrouter.ai/api/v1",
        max_tokens=8192,
        max_iterations=50,
        agent_interval=60,
        embedding_model="openai/text-embedding-ada-002",
        auto_commit=False,
    )
    initial.save()

    import cod_doc.api.deps as deps
    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        # `deps.get_config()` returns the lifespan-reloaded instance.
        yield client, deps.get_config()


# ── GET /settings ────────────────────────────────────────────────────────


def test_settings_get_renders_form_with_current_values(settings_client) -> None:
    client, _ = settings_client
    r = client.get("/settings")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    # Existing values shown in form fields (non-secret)
    assert 'value="anthropic/claude-3-haiku"' in r.text
    assert 'value="https://openrouter.ai/api/v1"' in r.text
    assert 'value="8192"' in r.text
    # API key NOT displayed in plaintext
    assert "sk-or-secret-12345" not in r.text


def test_settings_get_masks_api_key(settings_client) -> None:
    client, _ = settings_client
    r = client.get("/settings")
    # Mask shows last 4 chars only.
    assert "2345" in r.text
    assert "…2345" in r.text


def test_settings_get_handles_unset_api_key() -> None:
    Config().save()  # persist defaults (no api_key)
    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get("/settings")
    assert r.status_code == 200
    assert "Ключ не установлен" in r.text


# ── POST /settings ───────────────────────────────────────────────────────


def test_settings_post_saves_and_redirects(settings_client) -> None:
    client, cfg = settings_client
    r = client.post(
        "/settings",
        data={
            "api_key": "",  # empty → keep existing
            "base_url": "https://api.example.com/v1",
            "model": "test/model",
            "max_tokens": "4096",
            "auto_commit": "on",
            "max_iterations": "30",
            "agent_interval": "120",
            "embedding_model": "openai/text-embedding-3-small",
        },
        follow_redirects=False,
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/settings"
    # In-memory config updated
    assert cfg.base_url == "https://api.example.com/v1"
    assert cfg.model == "test/model"
    assert cfg.max_tokens == 4096
    assert cfg.auto_commit is True
    assert cfg.max_iterations == 30
    assert cfg.agent_interval == 120
    assert cfg.embedding_model == "openai/text-embedding-3-small"
    # API key NOT touched (empty form value → keep existing)
    assert cfg.api_key == "sk-or-secret-12345"


def test_settings_post_persists_to_config_file(settings_client, tmp_path: Path) -> None:
    """Config.save() writes to CONFIG_FILE (isolated by autouse fixture)."""
    client, _ = settings_client
    client.post(
        "/settings",
        data={
            "api_key": "",
            "base_url": "https://api.example.com/v1",
            "model": "test/persisted",
            "max_tokens": "1024",
            "auto_commit": "",
            "max_iterations": "10",
            "agent_interval": "30",
            "embedding_model": "openai/text-embedding-3-small",
        },
        follow_redirects=False,
    )
    # The autouse fixture in conftest.py points CONFIG_FILE at tmp_path / cod-doc-home / config.yaml
    home = tmp_path / "cod-doc-home"
    config_file = home / "config.yaml"
    assert config_file.exists()
    data = yaml.safe_load(config_file.read_text())
    assert data["model"] == "test/persisted"
    assert data["max_tokens"] == 1024
    assert data["auto_commit"] is False


def test_settings_post_explicit_dash_clears_api_key(settings_client) -> None:
    client, cfg = settings_client
    client.post(
        "/settings",
        data={
            "api_key": "-",
            "base_url": cfg.base_url,
            "model": cfg.model,
            "max_tokens": str(cfg.max_tokens),
            "auto_commit": "" if not cfg.auto_commit else "on",
            "max_iterations": str(cfg.max_iterations),
            "agent_interval": str(cfg.agent_interval),
            "embedding_model": cfg.embedding_model,
        },
        follow_redirects=False,
    )
    assert cfg.api_key == ""


def test_settings_post_new_api_key_replaces(settings_client) -> None:
    client, cfg = settings_client
    client.post(
        "/settings",
        data={
            "api_key": "sk-newer-secret-9876",
            "base_url": cfg.base_url,
            "model": cfg.model,
            "max_tokens": str(cfg.max_tokens),
            "auto_commit": "" if not cfg.auto_commit else "on",
            "max_iterations": str(cfg.max_iterations),
            "agent_interval": str(cfg.agent_interval),
            "embedding_model": cfg.embedding_model,
        },
        follow_redirects=False,
    )
    assert cfg.api_key == "sk-newer-secret-9876"


def test_settings_get_renders_model_preset_dropdown(settings_client) -> None:
    """COD-059: settings page exposes a curated <select> of LLM presets."""
    client, _ = settings_client
    r = client.get("/settings")
    # Dropdown is wired
    assert 'id="model-preset"' in r.text
    assert "syncModelPreset" in r.text
    # At least the default Sonnet entry is listed with context + price tags
    assert "Claude Sonnet 5.5" in r.text
    assert "GLM 5.3 Flash" in r.text
    assert "1M ctx" in r.text
    assert "per 1M tok" in r.text
    # Custom-fallback option exists
    assert "__custom__" in r.text


def test_settings_get_marks_unknown_model_as_custom(settings_client) -> None:
    """A model not in the catalog → custom option selected."""
    client, _ = settings_client
    # Fixture sets model="anthropic/claude-3-haiku", which is NOT in the catalog.
    r = client.get("/settings")
    # The "Custom" <option> is selected
    assert 'value="__custom__" selected' in r.text


def test_settings_get_marks_known_preset_selected() -> None:
    """A catalog model on the OpenRouter endpoint → that preset is selected."""
    Config(
        api_key="sk-test",
        model="anthropic/claude-sonnet-5.5",
        base_url="https://openrouter.ai/api/v1",
    ).save()
    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        r = client.get("/settings")
    assert r.status_code == 200
    # The catalog option for Sonnet 5.5 is rendered with selected attribute
    assert 'value="anthropic/claude-sonnet-5.5"' in r.text
    assert "selected" in r.text


def test_settings_get_renders_embedding_backend_dropdown(settings_client) -> None:
    """COD-043: settings page exposes openai / openrouter / local backends."""
    client, _ = settings_client
    r = client.get("/settings")
    body = r.text
    assert 'name="embedding_backend"' in body
    assert "OpenAI-compatible" in body
    assert "Local sentence-transformers" in body
    assert 'value="openai"' in body
    assert "checked" in body


def test_settings_page_is_grouped_and_offers_presets(settings_client) -> None:
    """Subgroups plus ready-made model, lite and embedding presets."""
    client, _ = settings_client
    r = client.get("/settings")
    body = r.text
    for legend in ("Source", "Models", "Generation limits", "Embeddings", "Agent"):
        assert f"<legend>{legend}</legend>" in body
    assert 'name="model_bundle"' in body
    assert "Balanced" in body
    assert 'id="lite-preset"' in body
    assert 'id="embedding-preset"' in body
    assert "Qwen3 Embedding 8B" in body
    assert "Same as main model" in body


def test_settings_post_persists_embedding_backend(settings_client) -> None:
    client, cfg = settings_client
    client.post(
        "/settings",
        data={
            "api_key": "",
            "base_url": cfg.base_url,
            "model": cfg.model,
            "max_tokens": str(cfg.max_tokens),
            "auto_commit": "" if not cfg.auto_commit else "on",
            "max_iterations": str(cfg.max_iterations),
            "agent_interval": str(cfg.agent_interval),
            "embedding_model": "all-MiniLM-L6-v2",
            "embedding_backend": "local",
        },
        follow_redirects=False,
    )
    assert cfg.embedding_backend == "local"
    assert cfg.embedding_model == "all-MiniLM-L6-v2"


def test_settings_post_rejects_unknown_backend_falling_back_to_openai(settings_client) -> None:
    client, cfg = settings_client
    cfg.embedding_backend = "openai"
    client.post(
        "/settings",
        data={
            "api_key": "",
            "base_url": cfg.base_url,
            "model": cfg.model,
            "max_tokens": str(cfg.max_tokens),
            "auto_commit": "" if not cfg.auto_commit else "on",
            "max_iterations": str(cfg.max_iterations),
            "agent_interval": str(cfg.agent_interval),
            "embedding_model": cfg.embedding_model,
            "embedding_backend": "weird",
        },
        follow_redirects=False,
    )
    # Unknown values fall back to openai (no validation error to the user —
    # the form is constrained to the dropdown's options anyway).
    assert cfg.embedding_backend == "openai"


def test_settings_post_uncheck_auto_commit_clears_it(settings_client) -> None:
    """Checkbox absent in form → auto_commit becomes False."""
    client, cfg = settings_client
    cfg.auto_commit = True

    client.post(
        "/settings",
        data={
            "api_key": "",
            "base_url": cfg.base_url,
            "model": cfg.model,
            "max_tokens": str(cfg.max_tokens),
            # no auto_commit field
            "max_iterations": str(cfg.max_iterations),
            "agent_interval": str(cfg.agent_interval),
            "embedding_model": cfg.embedding_model,
        },
        follow_redirects=False,
    )
    assert cfg.auto_commit is False


def test_settings_ollama_source_drops_unrelated_fields() -> None:
    """Ollama tag is a preset; URL, bundles and a free-text id are not shown."""
    Config(
        api_key="sk",
        base_url="https://ollama.com/v1",
        model="glm-5.3",
        lite_model="gemma4:31b",
    ).save()
    from cod_doc.api.server import app

    with TestClient(app, raise_server_exceptions=True) as client:
        body = client.get("/settings").text
    assert 'id="base-url-field" hidden' in body
    assert 'id="bundle-group" hidden' in body
    assert 'id="model-id-field" hidden' in body
    assert 'id="provider-row"' in body
    assert "Ollama Cloud" in body
    assert "Direct API" in body
    assert "GLM 5.3" in body
    assert "Kimi K3" in body


def test_settings_post_local_ollama_fills_placeholder_key(settings_client) -> None:
    client, cfg = settings_client
    cfg.api_key = ""
    client.post(
        "/settings",
        data={
            "api_key": "",
            "base_url": "http://127.0.0.1:11434/v1",
            "model": "llama3.3",
            "max_tokens": str(cfg.max_tokens),
            "max_iterations": str(cfg.max_iterations),
            "agent_interval": str(cfg.agent_interval),
            "embedding_model": cfg.embedding_model,
        },
        follow_redirects=False,
    )
    assert cfg.api_key == "ollama"
    assert cfg.base_url == "http://127.0.0.1:11434/v1"


# ── обновление списка моделей ────────────────────────────────────────────


@pytest.fixture
def models_api(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    import httpx

    calls: list[dict[str, object]] = []

    def fake_get(url: str, **kwargs: object) -> httpx.Response:
        calls.append({"url": url, **kwargs})
        return httpx.Response(
            200, json={"data": [{"id": "vendor/fresh"}]}, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(httpx, "get", fake_get)
    return calls


def test_models_refresh_updates_page_and_leaves_config(settings_client, models_api) -> None:
    client, cfg = settings_client
    assert 'value="vendor/fresh"' not in client.get("/settings").text
    r = client.post("/settings/models/refresh", data={"base_url": cfg.base_url})
    assert r.status_code == 200
    assert r.json()["main"][0]["models"][0]["model_id"] == "vendor/fresh"
    assert models_api[0]["headers"] == {"Authorization": "Bearer sk-or-secret-12345"}
    assert cfg.model == "anthropic/claude-3-haiku"
    body = client.get("/settings").text
    assert body.count('value="vendor/fresh"') == 2  # основная и лёгкая
    assert 'id="models-gone"' in body  # модели из конфига у провайдера нет


def test_models_refresh_does_not_send_saved_key_elsewhere(settings_client, models_api) -> None:
    client, _ = settings_client
    client.post("/settings/models/refresh", data={"base_url": "https://evil.example/v1"})
    assert models_api[0]["headers"] == {}


def test_models_refresh_reports_error(settings_client) -> None:
    client, _ = settings_client
    r = client.post("/settings/models/refresh", data={"base_url": "file:///etc/passwd"})
    assert r.status_code == 502
    assert "https://host/v1" in r.json()["error"]


def test_settings_numbers_pass_browser_validation(settings_client) -> None:
    """Значение мимо сетки min/step браузер не отправит: Save молча не сработает."""
    import re

    client, _ = settings_client
    checked = 0
    for tag in re.findall(r'<input type="number"[^>]*>', client.get("/settings").text):
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', tag))
        if not attrs["value"]:
            continue
        low = int(attrs.get("min", 0))
        assert (int(attrs["value"]) - low) % int(attrs.get("step", 1)) == 0, tag
        checked += 1
    assert checked >= 5
