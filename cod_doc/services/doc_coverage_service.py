"""Хватает ли документов проекта, чтобы писать по ним истории: вердикт лёгкой модели.

Модель видит опись — тип, ключ, заголовок и начало преамбулы каждого документа. Последний
вердикт лежит в ``.cod-doc/context_coverage.json``: страница историй показывает его без
нового запроса.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NotRequired, TypedDict

from cod_doc.services import ai_text, doc_privacy, doc_service, llm_privacy

if TYPE_CHECKING:
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.config import Config
    from cod_doc.domain.ids import ProjectId

CACHE_FILE = "context_coverage.json"

_PREAMBLE_CHARS = 120
_MAX_TOKENS = 1200
_MAX_STRENGTHS = 5
_MAX_GAPS = 5


class DocCoveragePayload(TypedDict):
    summary: str
    strengths: list[str]
    gaps: list[str]
    recommendation: str
    generated_at: str
    error: NotRequired[str]


def inventory(session: Session, project_id: ProjectId, cfg: Config) -> str:
    """Опись документов для промпта.

    Опись уходит модели: документ под llm-ignore, restricted или с меткой, которой
    эта версия не знает, в неё не попадает — тот же отказ, что у ассистента.
    """
    policy = doc_privacy.policy_for(session, project_id, cfg)
    closed = doc_privacy.doc_gate(session, project_id, policy)
    lines = []
    for d in doc_service.list_for_project(session, project_id):
        if closed(d):
            continue
        preamble = llm_privacy.cut(policy, d.preamble or "", _PREAMBLE_CHARS).replace("\n", " ")
        lines.append(f"- [{d.type}] {d.doc_key}: {d.title} — {preamble}")
    return "\n".join(lines) or "(no documents)"


def build_prompt(inventory: str) -> str:
    return (
        "You are advising a product analyst who is about to run AI story "
        "generation against this project's documentation. Assess the doc "
        "coverage and answer:\n"
        "1. Which doc types are strong / weak for story generation?\n"
        "2. What specific gaps would most improve generated stories?\n"
        "3. Which existing docs should be prioritised as context, beyond MASTER.md?\n\n"
        f"Doc inventory:\n{inventory}\n\n"
        "Return ONLY a valid JSON object (no markdown fences):\n"
        "{\n"
        '  "summary": "2-3 sentence assessment of overall coverage",\n'
        '  "strengths": ["short phrase", ...],\n'
        '  "gaps": ["doc_type — concrete description of what is missing", ...],\n'
        '  "recommendation": "1-2 sentence next-action suggestion"\n'
        "}\n"
        "Max 5 strengths, max 5 gaps. Same language as the doc titles."
    )


def parse_reply(raw: str) -> DocCoveragePayload:
    """Разобрать ответ модели; не JSON-объект — исключение."""
    data = json.loads(ai_text.strip_fence(raw))
    return {
        "summary": str(data.get("summary", "")),
        "strengths": [str(x) for x in data.get("strengths", [])][:_MAX_STRENGTHS],
        "gaps": [str(x) for x in data.get("gaps", [])][:_MAX_GAPS],
        "recommendation": str(data.get("recommendation", "")),
        "generated_at": datetime.now(UTC).isoformat(),
    }


def analyze(
    session: Session, project_id: ProjectId, cfg: Config, cache_dir: Path
) -> DocCoveragePayload:
    """Спросить модель и сохранить вердикт в ``cache_dir``.

    Сбой модели, разбора или записи — вердикт с ``error``; прежний кэш остаётся.
    """
    prompt = build_prompt(inventory(session, project_id, cfg))
    try:
        coverage = parse_reply(ai_text._call_lite_raw(prompt, cfg, max_tokens=_MAX_TOKENS))
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / CACHE_FILE).write_text(json.dumps(coverage, ensure_ascii=False, indent=2))
    except Exception as exc:
        return {
            "summary": "",
            "strengths": [],
            "gaps": [],
            "recommendation": "",
            "generated_at": "",
            "error": str(exc),
        }
    return coverage
