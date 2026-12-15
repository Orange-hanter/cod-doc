"""cod-doc models refresh|list."""

from __future__ import annotations

import json

import httpx
import pytest
from click.testing import CliRunner

from cod_doc.cli import main
from cod_doc.config import Config


@pytest.fixture(autouse=True)
def _api(monkeypatch: pytest.MonkeyPatch) -> None:
    Config(model="gone/model", base_url="https://openrouter.ai/api/v1").save()
    monkeypatch.setattr(
        httpx,
        "get",
        lambda url, **_: httpx.Response(
            200, json={"data": [{"id": "x/new"}]}, request=httpx.Request("GET", url)
        ),
    )


def test_list_before_refresh_points_to_refresh() -> None:
    result = CliRunner().invoke(main, ["models", "list"])
    assert result.exit_code == 1
    assert "models refresh" in result.output


def test_refresh_then_list() -> None:
    result = CliRunner().invoke(main, ["models", "refresh", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["added"] == ["x/new"]
    assert data["configured_missing"] == ["gone/model"]
    listed = CliRunner().invoke(main, ["models", "list"])
    assert "x/new" in listed.output


def test_unknown_provider_lists_known() -> None:
    result = CliRunner().invoke(main, ["models", "refresh", "--provider", "nope"])
    assert result.exit_code != 0
    assert "ollama-cloud" in result.output
