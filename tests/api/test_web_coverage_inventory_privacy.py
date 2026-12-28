"""Опись документов для LLM на странице историй не несёт закрытых документов (DEBT-090)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import DocumentModel
from cod_doc.services import ai_text

from .test_web_stories import stories_client  # noqa: F401 — переиспользуем фикстуру

if TYPE_CHECKING:
    import pytest

#: Секреты подряд: обрезка преамбулы попадает внутрь одного из них (DEBT-101).
_WALL = f"{'AKIA' + 'Q' * 16} " * 20


def test_inventory_skips_closed_documents(
    stories_client,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, entry, project_id = stories_client[:3]
    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    now = datetime.now(UTC)
    labels = {"open": "internal", "secret": "restricted", "future": "embargo", "hidden": "public"}
    labels["byfile"] = "public"
    with transactional(make_session_factory(engine)) as s:
        for key, label in labels.items():
            s.add(
                DocumentModel(
                    project_id=project_id,
                    doc_key=key,
                    path=f"docs/{key}.md",
                    type="guide",
                    status="active",
                    title=f"Т-{key}",
                    preamble=f"тело-{key} {_WALL}",
                    sensitivity=label,
                    frontmatter_json={},
                    created=now,
                    last_updated=now,
                )
            )
    engine.dispose()
    (Path(entry.path) / ".cod-doc" / "llm-ignore").write_text("doc:hidden\ndocs/byfile.md\n")

    prompts: list[str] = []

    def _fake(prompt: str, *_a: object, **_k: object) -> str:
        prompts.append(prompt)
        return '{"summary": "ok"}'

    monkeypatch.setattr(ai_text, "_call_lite_raw", _fake)
    assert client.post("/p/demo/stories/coverage/analyze").status_code == 200
    seen = {key for key in labels if f"тело-{key}" in prompts[0] or f"Т-{key}" in prompts[0]}
    assert seen == {"open"}
    assert "[masked:" in prompts[0]
    assert "AKIA" not in prompts[0]
