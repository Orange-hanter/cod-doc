"""Unit tests for ai_generate — generation pipeline + draft coercion."""

from __future__ import annotations

import pytest

from cod_doc.config import Config
from cod_doc.services import ai_generate
from cod_doc.services.ai_text import AIBackendError


def _cfg() -> Config:
    return Config(api_key="sk-test", model="test/m", base_url="https://x")


def _stub_chat_json(payload: dict, monkeypatch) -> None:
    def fake(system_prompt: str, user_msg: str, *, cfg):
        return payload, ai_generate.GenerationMeta(
            model="test/m", input_tokens=10, output_tokens=20, duration_ms=50
        )

    monkeypatch.setattr(ai_generate, "_chat_json", fake)


# ── generate_stories ────────────────────────────────────────────────────


def test_generate_stories_parses_payload(monkeypatch) -> None:
    _stub_chat_json(
        {
            "stories": [
                {
                    "persona": "developer",
                    "narrative": "I want X so that Y",
                    "priority": "high",
                    "acceptance": ["A", "B"],
                },
                {
                    "persona": "ops",
                    "narrative": "I want Z so that W",
                    "priority": "garbage",  # → falls back to medium
                    "acceptance": [],
                },
            ]
        },
        monkeypatch,
    )
    drafts, meta = ai_generate.generate_stories("docs", cfg=_cfg())
    assert len(drafts) == 2
    assert drafts[0].priority == "high"
    assert drafts[0].acceptance == ["A", "B"]
    assert drafts[1].priority == "medium"
    assert meta.input_tokens == 10


def test_generate_stories_rejects_empty_input() -> None:
    with pytest.raises(AIBackendError, match="empty"):
        ai_generate.generate_stories("   ", cfg=_cfg())


def test_generate_stories_requires_stories_array(monkeypatch) -> None:
    _stub_chat_json({"items": []}, monkeypatch)
    with pytest.raises(AIBackendError, match="stories"):
        ai_generate.generate_stories("docs", cfg=_cfg())


def test_generate_stories_validates_required_fields(monkeypatch) -> None:
    _stub_chat_json(
        {"stories": [{"persona": "", "narrative": "I want X"}]},
        monkeypatch,
    )
    with pytest.raises(AIBackendError, match="persona or narrative"):
        ai_generate.generate_stories("docs", cfg=_cfg())


def test_generate_stories_catalog_only_when_non_empty(monkeypatch) -> None:
    """PER-014: справочник и правила ролей уходят в промпт, только если он не пуст."""
    calls: list[tuple[str, str]] = []

    def fake(system_prompt: str, user_msg: str, *, cfg):
        calls.append((system_prompt, user_msg))
        return {
            "stories": [{"acted_by": ["owner"], "concerns": "platform", "narrative": "I want X"}]
        }, ai_generate.GenerationMeta(model="test/m")

    monkeypatch.setattr(ai_generate, "_chat_json", fake)
    drafts, _ = ai_generate.generate_stories(
        "docs", cfg=_cfg(), personas=[("owner", "Владелец", "human")]
    )
    assert "Persona catalog:\n- owner — Владелец (kind: human)" in calls[0][1]
    assert "Система должна" in calls[0][0]
    assert (drafts[0].acted_by, drafts[0].concerns) == (["owner"], ["platform"])

    ai_generate.generate_stories("docs", cfg=_cfg())
    assert calls[1][0] == ai_generate._STORY_SYSTEM_PROMPT
    assert "Persona catalog" not in calls[1][1]


# ── generate_master_from_folder ─────────────────────────────────────────


def test_generate_master_returns_md_and_coverage(monkeypatch) -> None:
    _stub_chat_json(
        {
            "master_md": "# Project Master\n\n## Sections\n- A: Core",
            "coverage_tasks": [
                {
                    "title": "Document API auth flow",
                    "type": "docs",
                    "priority": "medium",
                    "section_letter": "A",
                }
            ],
        },
        monkeypatch,
    )
    draft, meta = ai_generate.generate_master_from_folder(
        [("README.md", "hello"), ("arch.md", "world")], cfg=_cfg()
    )
    assert "Project Master" in draft.master_md
    assert len(draft.coverage_tasks) == 1
    assert draft.files_seen == ["README.md", "arch.md"]
    assert meta.model == "test/m"


def test_generate_master_rejects_empty_files() -> None:
    with pytest.raises(AIBackendError, match="No files"):
        ai_generate.generate_master_from_folder([], cfg=_cfg())


def test_generate_master_requires_master_md(monkeypatch) -> None:
    _stub_chat_json({"coverage_tasks": []}, monkeypatch)
    with pytest.raises(AIBackendError, match="master_md"):
        ai_generate.generate_master_from_folder([("a.md", "x")], cfg=_cfg())
