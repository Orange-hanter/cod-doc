"""Закрытые документы и файлы не уходят модели из генераторов веб-интерфейса (DEBT-097).

Подменяется ``_chat_json``: проверяется сам текст промпта, а не аргументы генератора.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest

from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import DocumentModel
from cod_doc.services import ai_generate

from .test_web_stories import stories_client  # noqa: F401 — переиспользуем фикстуру

if TYPE_CHECKING:
    from pathlib import Path

    from cod_doc.config import ProjectEntry
    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonObject

_LABELS = {
    "open": "internal",
    "secret": "restricted",
    "future": "embargo",
    "hidden": "public",
    "byfile": "public",
}
_REASONS = {
    "secret": "restricted",
    "future": "restricted",
    "hidden": "llm-ignore",
    "byfile": "llm-ignore",
}


def _seed(entry: ProjectEntry, project_id: ProjectId, docs: dict[str, tuple[str, str]]) -> None:
    """Документы ``ключ → (путь, метка)``; тело — ``тело-<ключ>``."""
    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    now = datetime.now(UTC)
    with transactional(make_session_factory(engine)) as s:
        for key, (path, label) in docs.items():
            s.add(
                DocumentModel(
                    project_id=project_id,
                    doc_key=key,
                    path=path,
                    type="guide",
                    status="active",
                    title=key,
                    preamble=f"тело-{key}",
                    sensitivity=label,
                    frontmatter_json={},
                    created=now,
                    last_updated=now,
                )
            )
    engine.dispose()


def _ignore(entry: ProjectEntry, *rules: str) -> None:
    (entry.cod_doc_dir / "llm-ignore").write_text("\n".join(rules) + "\n", encoding="utf-8")


@pytest.fixture
def prompts(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []

    def _fake(_system: str, user: str, **_k: object) -> tuple[JsonObject, object]:
        sent.append(user)
        reply: JsonObject = {
            "doc_key": "guides/new",
            "title": "Новый",
            "sections": [],
            "master_md": "# Project Master",
            "coverage_tasks": [],
            "stories": [],
        }
        return reply, ai_generate.GenerationMeta(model="test/m")

    monkeypatch.setattr(ai_generate, "_chat_json", _fake)
    return sent


def test_doc_draft_skips_closed_sources_and_names_them(
    stories_client,  # noqa: F811
    prompts: list[str],
) -> None:
    client, entry, project_id = stories_client[:3]
    _seed(entry, project_id, {k: (f"docs/{k}.md", label) for k, label in _LABELS.items()})
    _ignore(entry, "doc:hidden", "docs/byfile.md")

    page = client.post("/p/demo/docs/generate", data={"source": list(_LABELS)}).text

    (prompt,) = prompts
    assert {k for k in _LABELS if k in prompt} == {"open"}
    assert "тело-open" in prompt
    for key, why in _REASONS.items():
        assert f"{key} ({why})" in page


def test_doc_draft_of_closed_sources_does_not_call_the_model(
    stories_client,  # noqa: F811
    prompts: list[str],
) -> None:
    client, entry, project_id = stories_client[:3]
    _seed(entry, project_id, {"secret": ("docs/secret.md", "restricted")})

    page = client.post("/p/demo/docs/generate", data={"source": "secret"}).text

    assert prompts == []
    assert "Все выбранные документы закрыты от модели." in page
    assert "secret (restricted)" in page


def test_master_import_skips_closed_files_and_names_them(
    stories_client,  # noqa: F811
    prompts: list[str],
) -> None:
    client, entry, project_id = stories_client[:3]
    docs: Path = entry.root / "docs"
    docs.mkdir()
    for key in (*_LABELS, "byfile", "legacy", "fresh", "twin"):
        (docs / f"{key}.md").write_text(f"тело-{key}", encoding="utf-8")
    (docs / "alias.md").symlink_to(docs / "secret.md")
    (docs / "label.md").write_text(
        "---\nsensitivity: restricted\n---\nтело-label", encoding="utf-8"
    )
    (docs / "broken.md").write_text(
        "---\nsensitivity: [restricted\n---\nтело-broken", encoding="utf-8"
    )
    (docs / "by#hash.md").write_text("тело-by#hash", encoding="utf-8")
    outside = entry.root.parent / "outside.md"
    outside.write_text("тело-escape", encoding="utf-8")
    (docs / "escape.md").symlink_to(outside)
    _seed(entry, project_id, {k: (f"docs/{k}.md", label) for k, label in _LABELS.items()})
    # Документ прежнего импорта: ни ключ, ни путь не содержат `docs/`.
    _seed(entry, project_id, {"legacy": ("legacy.md", "restricted")})
    # Два документа на один файл: закрывает любой, а не первый найденный.
    _seed(
        entry,
        project_id,
        {"docs/twin": ("docs/twin.md", "internal"), "twin": ("docs/twin.md", "restricted")},
    )
    _ignore(entry, "doc:hidden", "doc:docs/fresh", "docs/byfile.md", "docs/by#hash.md")

    page = client.post("/p/demo/import_master/scan", data={"intent": ""}).text

    (prompt,) = prompts
    assert "тело-open" in prompt
    by_file = dict.fromkeys(("byfile", "by#hash", "escape", "fresh"), "llm-ignore")
    by_label = dict.fromkeys(("alias", "legacy", "twin", "label", "broken"), "restricted")
    closed = _REASONS | by_file | by_label
    assert {k for k in closed if f"docs/{k}.md" in prompt or f"тело-{k}" in prompt} == set()
    for key, why in closed.items():
        assert f"docs/{key}.md ({why})" in page


def test_closed_files_do_not_use_up_the_scan_limit(
    stories_client,  # noqa: F811
    prompts: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cod_doc.api.web.pages import project

    monkeypatch.setattr(project, "_IMPORT_SCAN_LIMIT", 1)
    client, entry = stories_client[:2]
    entry.master_path.unlink()
    (entry.root / "a.md").write_text("тело-a", encoding="utf-8")
    (entry.root / "b.md").write_text("тело-b", encoding="utf-8")
    _ignore(entry, "a.md")

    client.post("/p/demo/import_master/scan", data={"intent": ""})

    assert "тело-b" in prompts[0]
    assert "тело-a" not in prompts[0]


@pytest.mark.parametrize("closed_by", ["llm-ignore", "restricted"])
def test_closed_master_does_not_reach_story_generation(
    stories_client,  # noqa: F811
    prompts: list[str],
    closed_by: str,
) -> None:
    client, entry, project_id = stories_client[:3]
    if closed_by == "llm-ignore":
        _ignore(entry, "MASTER.md")
    else:
        _seed(entry, project_id, {"MASTER": ("MASTER.md", "restricted")})

    page = client.post("/p/demo/stories/generate", data={"intent": ""}).text

    assert prompts == []
    assert f"MASTER.md закрыт от модели ({closed_by})." in page


def test_open_master_still_reaches_story_generation(
    stories_client,  # noqa: F811
    prompts: list[str],
) -> None:
    client = stories_client[0]

    client.post("/p/demo/stories/generate", data={"intent": ""})

    (prompt,) = prompts
    assert "# Project Master" in prompt
