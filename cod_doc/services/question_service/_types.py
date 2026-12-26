"""Error types + DTOs for question-service."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TypedDict

from cod_doc.domain.entities import (  # noqa: TC001 — FastMCP читает поля TypedDict в рантайме
    Priority,
    QuestionLinkKind,
    QuestionRelation,
    QuestionStatus,
)


class QuestionNotFoundError(LookupError):
    pass


class QuestionAlreadyExistsError(ValueError):
    pass


class QuestionStateError(ValueError):
    """Переход статуса, которого нет: resolve закрытого, reopen открытого и т. п."""


class QuestionOptionNotFoundError(LookupError):
    pass


@dataclass(slots=True)
class LinkCheck:
    """Результат проверки одной ссылки вопроса."""

    question_id: str
    to_kind: str
    to_ref: str
    relation: str
    resolved: bool | None
    broken_reason: str | None


@dataclass(slots=True)
class VerifyReport:
    """Итог ``verify_links``: ``unchecked`` — ссылки вида ``url`` (сеть не трогаем)."""

    checked: int = 0
    ok: int = 0
    broken: int = 0
    unchecked: int = 0
    broken_links: list[LinkCheck] = field(default_factory=list)


class OptionPayload(TypedDict):
    position: int
    title: str
    body: str | None
    chosen: bool


class QuestionLinkPayload(TypedDict):
    to_kind: QuestionLinkKind | str
    to_ref: str
    relation: QuestionRelation | str
    note: str | None
    resolved: bool | None
    broken_reason: str | None
    last_checked: str | None


class QuestionSummaryPayload(TypedDict):
    """Строка списка вопросов."""

    question_id: str
    title: str
    status: QuestionStatus
    priority: Priority | str
    owner: str | None
    resolved_by_adr: str | None
    created: str | None
    last_updated: str | None


class QuestionPayload(QuestionSummaryPayload):
    """Полная карточка вопроса."""

    question: str
    context: str | None
    resolution: str | None
    resolved_at: str | None
    source_doc_key: str | None
    author: str
    options: list[OptionPayload]
    links: list[QuestionLinkPayload]


class ImportedQuestionPayload(TypedDict):
    title: str
    status: QuestionStatus
    owner: str | None
    options: list[str]
    links: list[str]
    context_chars: int
    warnings: list[str]


class ImportResultPayload(TypedDict):
    doc_key: str
    mode: str
    file_path: str | None
    incoming_links: int
    skipped_links: list[str]
    questions: list[ImportedQuestionPayload]
    created: list[str]
    document_deleted: bool
    file_deleted: bool


class QuestionHintPayload(TypedDict):
    """Вопрос в подсказке рядом с задачей или документом."""

    question_id: str
    title: str
    status: QuestionStatus
    priority: Priority | str
    relation: QuestionRelation | str | None


class AnsweredQuestionPayload(TypedDict):
    question_id: str
    title: str
    tasks: list[str]


class ExcerptLine(TypedDict):
    no: int
    text: str


class CodeExcerptPayload(TypedDict):
    path: str
    start: int
    lines: list[ExcerptLine]
