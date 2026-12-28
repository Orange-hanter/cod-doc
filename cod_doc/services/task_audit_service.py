"""Аудит списка задач проекта лёгкой моделью: пробелы, застрявшие и противоречивые задачи.

Модель видит поля задач и признаки «есть описание» / «есть критерии», но не их тексты.
Последний отчёт пишется в ``.cod-doc/task_audit.json``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, NotRequired, TypedDict

from cod_doc.services import ai_text, task_service

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from sqlalchemy.orm import Session

    from cod_doc.config import Config
    from cod_doc.domain.ids import ProjectId

CACHE_FILE = "task_audit.json"

_MAX_TOKENS = 2048
_MAX_ISSUES = 8
_MAX_RECOMMENDATIONS = 5
_MAX_STRENGTHS = 4


class TaskAuditRow(TypedDict):
    """Задача, какой её видит модель."""

    task_id: str
    title: str
    status: str
    type: str
    priority: str
    plan_id: int | None
    section_id: int | None
    has_description: bool
    has_acceptance: bool
    blocked_reason: str


class TaskAuditIssue(TypedDict):
    severity: str
    category: str
    message: str
    task_ids: list[str]


class TaskAuditPayload(TypedDict):
    summary: str
    score: int
    issues: list[TaskAuditIssue]
    recommendations: list[str]
    strengths: list[str]
    generated_at: str
    task_count: int
    error: NotRequired[str]


def task_rows(session: Session, project_id: ProjectId) -> list[TaskAuditRow]:
    return [
        {
            "task_id": t.task_id,
            "title": t.title,
            "status": str(t.status),
            "type": str(t.type),
            "priority": str(t.priority),
            "plan_id": t.plan_id,
            "section_id": t.section_id,
            "has_description": bool(t.description and t.description.strip()),
            "has_acceptance": bool(t.acceptance and t.acceptance.strip()),
            "blocked_reason": t.blocked_reason or "",
        }
        for t in task_service.list_for_project(session, project_id)
    ]


def build_prompt(rows: Sequence[TaskAuditRow]) -> str:
    tasks_json = json.dumps(rows, ensure_ascii=False)
    return (
        "You are a senior project manager auditing a task list for an engineering team.\n\n"
        f"Task list (JSON):\n{tasks_json}\n\n"
        "Analyze all tasks and return a JSON object with these exact fields:\n"
        "{\n"
        '  "summary": "2-3 sentence overall assessment",\n'
        '  "score": 7,\n'
        '  "issues": [\n'
        '    {"severity": "critical|warning|info", "category": "short label",\n'
        '     "message": "concrete description", "task_ids": ["T-001", ...]}\n'
        "  ],\n"
        '  "recommendations": ["actionable step", ...],\n'
        '  "strengths": ["positive observation", ...]\n'
        "}\n\n"
        "Check for: missing descriptions or acceptance criteria; tasks stuck as "
        "'blocked' with no blocked_reason; 'in_progress' tasks that look stale; "
        "sequencing issues (high-priority tasks that may depend on lower-priority "
        "ones); plan/section distribution imbalances; duplicate or vague titles; "
        "any obvious coverage gaps.\n"
        "Max 8 issues, 5 recommendations, 4 strengths. "
        "Respond ONLY with valid JSON, no markdown fences."
    )


def parse_reply(raw: str, task_count: int) -> TaskAuditPayload:
    """Разобрать ответ модели; не JSON-объект — исключение."""
    data = json.loads(ai_text.strip_fence(raw))
    issues: list[TaskAuditIssue] = [
        {
            "severity": str(i.get("severity", "info")),
            "category": str(i.get("category", "")),
            "message": str(i.get("message", "")),
            "task_ids": [str(x) for x in i.get("task_ids", [])],
        }
        for i in data.get("issues", [])
    ]
    return {
        "summary": str(data.get("summary", "")),
        "score": int(data.get("score", 0)),
        "issues": issues[:_MAX_ISSUES],
        "recommendations": [str(x) for x in data.get("recommendations", [])][:_MAX_RECOMMENDATIONS],
        "strengths": [str(x) for x in data.get("strengths", [])][:_MAX_STRENGTHS],
        "generated_at": datetime.now(UTC).isoformat(),
        "task_count": task_count,
    }


def audit(rows: Sequence[TaskAuditRow], cfg: Config, cache_dir: Path) -> TaskAuditPayload:
    """Спросить модель и сохранить отчёт в ``cache_dir``.

    Принимает готовые ``task_rows``, а не сессию: база на время запроса не открыта.
    Сбой модели, разбора или записи — отчёт с ``error``; прежний кэш остаётся.
    """
    prompt = build_prompt(rows)
    try:
        report = parse_reply(ai_text._call_lite_raw(prompt, cfg, max_tokens=_MAX_TOKENS), len(rows))
        cache_dir.mkdir(parents=True, exist_ok=True)
        (cache_dir / CACHE_FILE).write_text(json.dumps(report, ensure_ascii=False, indent=2))
    except Exception as exc:
        return {
            "summary": "",
            "score": 0,
            "issues": [],
            "recommendations": [],
            "strengths": [],
            "generated_at": "",
            "task_count": len(rows),
            "error": str(exc),
        }
    return report
