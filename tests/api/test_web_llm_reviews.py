"""Проверки проекта моделью на страницах историй и задач: промпт, разбор, кэш (DEBT-102)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from cod_doc.domain.entities import Priority, TaskType
from cod_doc.infra.db import make_engine, make_session_factory, transactional
from cod_doc.infra.models import DocumentModel, PlanSectionModel
from cod_doc.services import ai_text, task_service

from .test_web_stories import stories_client  # noqa: F401 — переиспользуем фикстуру

if TYPE_CHECKING:
    from collections.abc import Callable

_COVERAGE = "/p/demo/stories/coverage/analyze"
_AUDIT = "/p/demo/tasks/audit"


@pytest.fixture
def ask(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], list[tuple[str, int]]]:
    """Подменить модель ответом; вернуть список (промпт, max_tokens)."""

    def _install(reply: str) -> list[tuple[str, int]]:
        calls: list[tuple[str, int]] = []

        def _fake(prompt: str, _cfg: object, *, max_tokens: int = 0) -> str:
            calls.append((prompt, max_tokens))
            return reply

        monkeypatch.setattr(ai_text, "_call_lite_raw", _fake)
        return calls

    return _install


def _seed(entry, project_id) -> None:
    engine = make_engine(f"sqlite:///{entry.cod_doc_dir / 'state.db'}")
    now = datetime.now(UTC)
    with transactional(make_session_factory(engine)) as s:
        s.add(
            DocumentModel(
                project_id=project_id, doc_key="guide", path="docs/guide.md", type="guide",
                status="active", title="Руководство", preamble="Первая\nвторая",
                sensitivity="internal", frontmatter_json={}, created=now, last_updated=now,
            )
        )  # fmt: skip
        task_service.create(
            s,
            project_id=project_id,
            title="Задача с описанием",
            type=TaskType.FEATURE,
            priority=Priority.MEDIUM,
            author="t",
            task_id="COR-001",
            plan_id=s.scalar(select(PlanSectionModel.plan_id)),
            section_id=s.scalar(select(PlanSectionModel.row_id)),
            description="есть",
        )
    engine.dispose()


def test_coverage_prompt_reply_and_cache(stories_client, ask) -> None:  # noqa: F811
    client, entry, project_id = stories_client[:3]
    _seed(entry, project_id)
    reply = {
        "summary": "сводка-покрытия",
        "strengths": [f"сила-{i}" for i in range(7)],
        "gaps": [f"пробел-{i}" for i in range(7)],
        "recommendation": "совет",
    }
    calls = ask(f"```json\n{json.dumps(reply, ensure_ascii=False)}\n```")

    html = client.post(_COVERAGE).text

    ((prompt, max_tokens),) = calls
    assert max_tokens == 1200
    assert "- [guide] guide: Руководство — Первая вторая" in prompt
    cache = json.loads((entry.cod_doc_dir / "context_coverage.json").read_text())
    assert cache.pop("generated_at")
    assert cache == reply | {"strengths": reply["strengths"][:5], "gaps": reply["gaps"][:5]}
    assert "сводка-покрытия" in html
    assert "сводка-покрытия" in client.get("/p/demo/stories").text


def test_task_audit_prompt_reply_and_cache(stories_client, ask) -> None:  # noqa: F811
    client, entry, project_id = stories_client[:3]
    _seed(entry, project_id)
    issue = {"severity": "warning", "category": "к", "message": "замечание", "task_ids": ["T-1"]}
    advice = [f"совет-{i}" for i in range(7)]
    strengths = [f"сила-{i}" for i in range(7)]
    reply = {
        "summary": "сводка-задач",
        "score": 7,
        "issues": [issue] * 10,
        "recommendations": advice,
        "strengths": strengths,
    }
    calls = ask(json.dumps(reply, ensure_ascii=False))

    html = client.post(_AUDIT).text

    ((prompt, max_tokens),) = calls
    assert max_tokens == 2048
    rows = json.loads(prompt.split("Task list (JSON):\n")[1].split("\n\nAnalyze")[0])
    (row,) = [r for r in rows if r["title"] == "Задача с описанием"]
    assert (row["status"], row["has_description"], row["has_acceptance"]) == ("todo", True, False)
    cache = json.loads((entry.cod_doc_dir / "task_audit.json").read_text())
    assert cache.pop("generated_at")
    assert cache == {
        "summary": "сводка-задач",
        "score": 7,
        "issues": [issue] * 8,
        "recommendations": advice[:5],
        "strengths": strengths[:4],
        "task_count": len(rows),
    }
    assert "сводка-задач" in html


@pytest.mark.parametrize("url", [_COVERAGE, _AUDIT])
@pytest.mark.parametrize("reply", ["не json", "[]"])
def test_unreadable_reply_is_shown_and_not_cached(
    stories_client,  # noqa: F811
    ask,
    url: str,
    reply: str,
) -> None:
    client, entry = stories_client[:2]
    ask(reply)

    response = client.post(url)

    assert response.status_code == 200
    assert ("Expecting value" if reply != "[]" else "has no attribute") in response.text
    assert not (entry.cod_doc_dir / "context_coverage.json").exists()
    assert not (entry.cod_doc_dir / "task_audit.json").exists()
