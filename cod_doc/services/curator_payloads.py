"""Форма doc card куратора (``curator_service.next``) — одна на MCP, CLI, веб и прогоны."""

from __future__ import annotations

from collections.abc import Mapping  # noqa: TC003 — FastMCP читает поля TypedDict в рантайме
from typing import NotRequired, TypedDict

from cod_doc.domain.entities import Priority  # noqa: TC001
from cod_doc.services.finding_service import FindingPayload  # noqa: TC001
from cod_doc.services.question_service import AnsweredQuestionPayload  # noqa: TC001


class AdvisoryDocs(TypedDict):
    count: int
    doc_keys: list[str]


class DriftCard(TypedDict):
    total_docs: int
    problem_count: int
    counts: dict[str, int]
    #: Строки ``DriftReport.as_payload`` — форму задаёт ``projection_service``.
    issues: list[Mapping[str, object]]
    advisory: AdvisoryDocs
    #: Дописывают поверхности: сервис слага не знает.
    project: NotRequired[str]


class LinkRow(TypedDict):
    """Нерезолвящаяся ссылка; в ответе остаются ``doc_key``/``code``/``body``."""

    doc_key: str
    code: str
    body: str
    anchor: NotRequired[str | None]
    path: NotRequired[str]
    title: NotRequired[str]
    severity: NotRequired[str]


class UnplacedCard(TypedDict):
    count: int
    tree_seeded: bool


class BrokenQuestionLink(TypedDict):
    question_id: str
    to_kind: str
    to_ref: str
    broken_reason: str | None


class StaleQuestion(TypedDict):
    question_id: str
    title: str
    priority: Priority | str


class QuestionsCard(TypedDict):
    broken_links: list[BrokenQuestionLink]
    stale: list[StaleQuestion]
    answered: list[AnsweredQuestionPayload]


class DocCard(TypedDict):
    drift: DriftCard
    links: list[LinkRow]
    master: list[dict[str, str]]
    findings: list[FindingPayload]
    unplaced: UnplacedCard
    questions: QuestionsCard


class PriorityItem(TypedDict):
    kind: str
    ref: str
    reason: str
    suggested_action: str


class SkillRef(TypedDict):
    name: str
    description: str
    body: NotRequired[str]


class Navigation(TypedDict):
    applicable_skills: list[SkillRef]
    next_actions: list[str]
    success_criteria: list[str]


class CuratorCounts(TypedDict):
    drift_issues: int
    drift_advisory: int
    links: int
    master: int
    findings: int
    unplaced: int
    question_links: int
    questions_stale: int
    questions_answered: int
    pending_proposals: int
    sync_conflicts: int
    priority_total: int


class CuratorMeta(TypedDict):
    generated_at: str
    truncated: bool
    counts: CuratorCounts
    not_collected: NotRequired[list[str]]


class CuratorQueue(TypedDict):
    card: DocCard
    priority: list[PriorityItem]
    navigation: Navigation
    meta: CuratorMeta
