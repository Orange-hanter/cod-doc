"""Advisory validators — return `list[ValidationIssue]` without raising.

Designed for the future `cod-doc audit` command and CI hooks; they cover
rules that are too strict / context-dependent to apply on every write
(verb-patterns, frontmatter freshness, owner-when-active, …). Surfaces
decide whether to escalate them to errors.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Protocol

from cod_doc.domain.entities import DocumentStatus, DocumentType, TaskType

from ._errors import ValidationIssue
from ._patterns import _FM007_REQUIRED_TYPES, _HTML_ENTITY_RE, _VERB_PATTERNS

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

# Import default when the file has no `type:` key (import_service fallback).
# A corpus that is still 100% this pair has not been classified — Orakul 2026-09.
_IMPORT_FALLBACK_TYPE = DocumentType.MODULE_SPEC.value
_IMPORT_FALLBACK_STATUS = DocumentStatus.DRAFT.value
_TY001_SAMPLE = 15


def audit_task_title(title: str, task_type: TaskType) -> list[ValidationIssue]:
    """Verb-pattern compliance per [task-plan.md §7].

    Recognized prefix → must match `task_type`. Unrecognized prefix → flag
    as warning (we don't know what it should map to).
    """
    if not isinstance(title, str) or not title.strip():
        return [ValidationIssue("TP-004", "error", "title is empty")]

    for pattern, expected in _VERB_PATTERNS:
        if pattern.match(title):
            if expected is task_type:
                return []
            return [
                ValidationIssue(
                    code="TP-004",
                    severity="error",
                    message=(
                        f"title verb-pattern matches type {expected.value!r} "
                        f"but task is declared as {task_type.value!r}"
                    ),
                    details={
                        "title": title,
                        "expected": expected.value,
                        "declared": task_type.value,
                    },
                )
            ]
    # No prefix matched.
    return [
        ValidationIssue(
            code="TP-004",
            severity="warning",
            message=(
                "title does not match any known verb-pattern "
                "(Test:, Test + Implement:, Implement:, Migration:, "
                "Refactor:, Fix:, Docs:)"
            ),
            details={"title": title},
        )
    ]


def audit_html_escaped_text(text: str, *, field: str = "text") -> list[ValidationIssue]:
    """PS-004: текст содержит HTML-сущности (`&amp;`, `&lt;`, `&#38;`, …).

    Источник искажения — вне cod-doc: на write-пути продукт не экранирует
    ничего, единственный `html_escape` живёт в рендере (`api/web/markdown.py`).
    Поэтому автозамена запрещена: `&amp;` может быть авторским текстом
    (например, заголовок про HTML). Функция только предупреждает — ничего не
    заменяет и никогда не бросает; не-строка или чистый текст дают `[]`.
    """
    if not isinstance(text, str) or "&" not in text:
        return []
    entities = list(dict.fromkeys(m.group(0) for m in _HTML_ENTITY_RE.finditer(text)))
    if not entities:
        return []
    return [
        ValidationIssue(
            code="PS-004",
            severity="warning",
            message=(
                f"{field} contains HTML entities {', '.join(entities)}: "
                "probably escaped outside cod-doc; not replaced automatically"
            ),
            details={"field": field, "entities": entities, "text": text},
        )
    ]


def is_import_fallback(
    *,
    type: DocumentType | str,
    status: DocumentStatus | str,
    frontmatter: Mapping[str, object] | None,
) -> bool:
    """True when the row still holds the silent import default.

    Authored ``type:`` in frontmatter means the file claimed a type even if
    the stored enum later coerced it. Missing ``type:`` plus
    ``module-spec``/``draft`` is the unclassified residue.
    """
    fm = frontmatter or {}
    if "type" in fm:
        return False
    type_str = type.value if isinstance(type, DocumentType) else str(type)
    status_str = status.value if isinstance(status, DocumentStatus) else str(status)
    return type_str == _IMPORT_FALLBACK_TYPE and status_str == _IMPORT_FALLBACK_STATUS


class _ImportedDoc(Protocol):
    @property
    def doc_key(self) -> str: ...
    @property
    def path(self) -> str: ...
    @property
    def type(self) -> DocumentType | str: ...
    @property
    def status(self) -> DocumentStatus | str: ...
    @property
    def frontmatter(self) -> Mapping[str, object] | None: ...


def audit_import_fallback(
    docs: Iterable[_ImportedDoc],
) -> list[ValidationIssue]:
    """TY-001: any document still on the import fallback pair.

    One corpus-level issue (not one row per file) so a 400-doc foreign
    import does not drown the audit table. ``cod-doc audit --strict``
    treats this as an error — classify in the DB, do not rewrite YAML.
    """
    keys = [
        doc.doc_key or doc.path
        for doc in docs
        if is_import_fallback(type=doc.type, status=doc.status, frontmatter=doc.frontmatter)
    ]
    if not keys:
        return []
    sample = keys[:_TY001_SAMPLE]
    more = len(keys) - len(sample)
    tail = f" (+{more} more)" if more else ""
    return [
        ValidationIssue(
            code="TY-001",
            severity="error",
            message=(
                f"{len(keys)} document(s) still have import fallback "
                f"type=module-spec status=draft and no authored type: "
                f"{', '.join(sample)}{tail}. Classify them in the DB; "
                f"do not rewrite the author's YAML."
            ),
            details={"count": len(keys), "sample": sample},
        )
    ]


def audit_frontmatter(
    *,
    type: DocumentType | str,
    status: DocumentStatus | str,
    owner: str | None,
    source_of_truth: bool,
    frontmatter: Mapping[str, object] | None = None,
    last_updated: datetime | None = None,
    now: datetime | None = None,
) -> list[ValidationIssue]:
    """Frontmatter rules per [frontmatter.md §6]."""
    issues: list[ValidationIssue] = []
    fm = frontmatter or {}
    status_str = status.value if isinstance(status, DocumentStatus) else status
    type_str = type.value if isinstance(type, DocumentType) else type

    # FM-002: status=active requires owner.
    if status_str == DocumentStatus.ACTIVE.value and not (owner and owner.strip()):
        issues.append(
            ValidationIssue(
                code="FM-002",
                severity="error",
                message="status=active requires a non-empty owner",
                details={"status": status_str},
            )
        )

    # FM-003: source_of_truth=false requires canonical_source.
    if not source_of_truth and not fm.get("canonical_source"):
        issues.append(
            ValidationIssue(
                code="FM-003",
                severity="error",
                message="source_of_truth=false requires a 'canonical_source' frontmatter field",
            )
        )

    # FM-004 / FM-005: last_updated freshness.
    if last_updated is not None:
        ref = now or datetime.now(UTC)
        if last_updated.tzinfo is None:
            last_updated = last_updated.replace(tzinfo=UTC)
        if last_updated > ref:
            issues.append(
                ValidationIssue(
                    code="FM-004",
                    severity="warning",
                    message="last_updated is in the future",
                    details={"last_updated": last_updated.isoformat()},
                )
            )
        elif status_str == DocumentStatus.ACTIVE.value and (ref - last_updated) > timedelta(
            days=180
        ):
            issues.append(
                ValidationIssue(
                    code="FM-005",
                    severity="warning",
                    message="active document is older than 180 days (stale-doc)",
                    details={
                        "last_updated": last_updated.isoformat(),
                        "age_days": (ref - last_updated).days,
                    },
                )
            )

    # FM-007: sensitivity field expected for spec/architecture/standard.
    if type_str in _FM007_REQUIRED_TYPES and "sensitivity" not in fm:
        issues.append(
            ValidationIssue(
                code="FM-007",
                severity="warning",
                message=(
                    f"document of type '{type_str}' should declare a 'sensitivity' "
                    "field (defaulting to 'internal')"
                ),
                details={"type": type_str},
            )
        )

    return issues


def audit_sensitivity(
    *,
    body: str,
    declared_sensitivity: str | None = None,
) -> list[ValidationIssue]:
    """Scan a document body for secrets / PII (advisory).

    Returns one `SD-001` issue per finding from `SensitivityScanner`. Public /
    internal documents with high-confidence findings get `severity=error`;
    confidential / restricted bodies get `severity=warning` (the content is
    expected to live behind a clearance gate, but secrets in plaintext still
    warrant a flag).
    """
    from cod_doc.services import sensitivity_scanner as _scanner

    issues: list[ValidationIssue] = []
    findings = _scanner.scan(body)
    if not findings:
        return issues
    high_clearance = (declared_sensitivity or "").lower() in {"confidential", "restricted"}
    for f in findings:
        is_high_conf_secret = f.kind != "pii_contact" and f.confidence >= 0.9
        severity = "warning" if (high_clearance or not is_high_conf_secret) else "error"
        issues.append(
            ValidationIssue(
                code="SD-001",
                severity=severity,
                message=f"sensitive content detected: {f.kind} (line {f.line})",
                details={
                    "kind": f.kind,
                    "line": f.line,
                    "snippet": f.snippet,
                    "confidence": f.confidence,
                },
            )
        )
    return issues
