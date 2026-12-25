"""Read-тулы хода ассистента (RFC 37 §3.5, §13.4, §15.4): имя → вызов сервиса в процессе.

Результат — компактный текст для промпта: усечён до ``read_tokens`` и замаскирован.
Источник под ``llm-ignore`` или документ ``restricted`` не читается вовсе. Тулы ничего
не пишут (ни ``ensure_index`` поиска, ни ``relation_service.verify``). ``services/``
не вправе импортировать ``mcp``, поэтому сериализация здесь своя.

``code_excerpt`` — не MCP-тул и в ``READER_TOOLS`` его нет: он читает файл под корнем
проекта и уже используется страницей вопроса. Гейт допускает его через
``INTERNAL_READ_TOOLS``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, TypeAdapter
from sqlalchemy import select

from cod_doc.domain.entities import EntityKind
from cod_doc.domain.json_types import JsonValue  # noqa: TC001 — pydantic читает в рантайме
from cod_doc.domain.relations import EntityRef, RefKind
from cod_doc.infra.models import DocumentModel, ProjectModel
from cod_doc.infra.models.structure import (
    CodeContractModel,
    CodeEntityModel,
    CodeStructureSnapshotModel,
)
from cod_doc.services import (
    activity_service,
    adr_service,
    doc_service,
    entity_ref,
    finding_service,
    link_service,
    llm_privacy,
    question_service,
    relation_service,
    revision_service,
    search_service,
    story_service,
    task_service,
)
from cod_doc.services.serializers import task_to_dict
from cod_doc.services.structure_context import build_structure_context
from cod_doc.services.structure_protocol import PUBLISHABLE_TRUST

from . import lens_context
from .lens_context import render_fields

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Mapping, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.agent.adapters.base import ToolParam
    from cod_doc.domain.ids import ProjectId
    from cod_doc.domain.json_types import JsonMapping

__all__ = [
    "INTERNAL_READ_TOOLS",
    "READ_TOOLS",
    "ReadContext",
    "ReadResult",
    "ReadTool",
    "ReadToolError",
    "SourceRef",
    "call",
    "function_defs",
]

#: Тулы вне ``mcp.access_policy.READER_TOOLS``; обоснование — в докстринге модуля.
INTERNAL_READ_TOOLS: Final = frozenset({"code_excerpt"})
_CHARS_PER_TOKEN: Final = 4
_CUT: Final = "\n…[обрезано]"
_SEARCH_MAX: Final = 8
_REVISIONS_MAX: Final = 10
_ACTIVITY_MAX: Final = 20
_ERR_MAX: Final = 300
_SEARCH_KIND_REF: Final = {"doc": "document"}
_DOC_SCOPE_KINDS: Final = ("doc", "document", "section")
_CODE_REF_PREFIXES: Final = ("entity:", "contract:")
_REVISION_KINDS: Final = ("document", "section", "task", "plan", "story", "module")
_CONTEXT_KINDS: Final = ("document", "task", "plan", "module", "question", "adr", "story")


class ReadToolError(Exception):
    def __init__(self, code: Literal["unknown_tool", "bad_args"], message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class SourceRef:
    kind: str  # RefKind или 'revision' / 'activity' / 'search'
    ref: str  # 'document:KEY', 'section:KEY#anchor', 'code:path#L1-L20'
    revision: str | None


@dataclass(frozen=True, slots=True)
class ReadResult:
    tool: str
    args: JsonMapping
    text: str  # что увидит модель: усечено и замаскировано
    refs: tuple[SourceRef, ...]  # что зарегистрировать как evidence
    tokens: int
    truncated: bool = False
    masked: int = 0
    refused: Literal["llm-ignore", "restricted"] | None = None
    refused_count: int = 0  # отфильтрованные элементы списка (поиск, связи)
    error: str | None = None  # 'not-found' и т.п.: модель видит и может исправить аргументы
    #: Источники показанного текста — в ``sources`` реплик хода для перепроверки (ASI-089).
    sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReadContext:
    session: Session
    project_id: ProjectId
    policy: llm_privacy.PrivacyPolicy
    read_tokens: int  # cfg.assist.read_tokens


class ArgSpec(TypedDict):
    """JSON Schema одного аргумента read-тула."""

    type: Literal["string", "integer"]
    description: str
    enum: NotRequired[list[str]]
    minimum: NotRequired[int]
    maximum: NotRequired[int]


class ArgsSchema(TypedDict):
    """JSON Schema объекта аргументов read-тула."""

    type: Literal["object"]
    properties: dict[str, ArgSpec]
    required: list[str]
    additionalProperties: bool


@dataclass(frozen=True, slots=True)
class ReadTool:
    name: str
    description: str  # одна строка для модели
    params: ArgsSchema
    run: Callable[[ReadContext, JsonMapping], ReadResult]


@dataclass(frozen=True, slots=True)
class _Draft:
    text: str
    refs: tuple[tuple[str, str], ...] = ()  # (kind, ref)
    refused_count: int = 0
    #: Источники текста, если не совпадают с ``refs`` (событие — его документ).
    sources: tuple[str, ...] | None = None


class _Refused(Exception):
    def __init__(self, reason: Literal["llm-ignore", "restricted"]) -> None:
        super().__init__(reason)
        self.reason = reason


# --- аргументы тулов ----------------------------------------------------------------------
# Тексты ошибок для модели строит ``_check_args``; модели разбирают уже проверенное.


class _Args(BaseModel):
    model_config = ConfigDict(frozen=True)


class _ContextGetArgs(_Args):
    target_kind: str
    target_id: str
    depth: str = "L1"


class _CtxSearchArgs(_Args):
    query: str
    scope: str | None = None
    limit: int = _SEARCH_MAX


class _DocArgs(_Args):
    doc_key: str


class _DocSectionArgs(_Args):
    doc_key: str
    anchor: str


class _QuestionArgs(_Args):
    question_id: str


class _AdrArgs(_Args):
    adr_id: str


class _TaskArgs(_Args):
    task_id: str


class _StoryArgs(_Args):
    story_id: str


class _FindingArgs(_Args):
    finding_uid: str


class _RelationsArgs(_Args):
    ref: str
    direction: Literal["out", "in", "both"] = "both"


class _RevisionArgs(_Args):
    revision_id: str


class _RevisionListArgs(_Args):
    kind: str
    ref: str
    limit: int = _REVISIONS_MAX


class _ActivityArgs(_Args):
    scope_kind: str | None = None
    scope_id: str | None = None
    limit: int = _ACTIVITY_MAX


class _StructureArgs(_Args):
    path: str


class _CodeArgs(_Args):
    ref: str


class _StructureData(TypedDict):
    """Поля среза структуры, которые идут в промпт."""

    entities: list[dict[str, JsonValue]]
    contracts: list[dict[str, JsonValue]]
    dependencies: list[dict[str, JsonValue]]
    gaps: list[dict[str, JsonValue]]
    suggestedFiles: list[str]


class _ExcerptLine(TypedDict):
    no: int
    text: str


class _Excerpt(TypedDict):
    path: str
    lines: list[_ExcerptLine]


_STRUCTURE: Final = TypeAdapter(_StructureData)
_EXCERPT: Final = TypeAdapter(_Excerpt)


def _str_or_none(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None


# --- приватность -------------------------------------------------------------------------


def _gate(ctx: ReadContext, ref: str) -> None:
    if llm_privacy.is_ignored(ctx.policy, ref):
        raise _Refused("llm-ignore")


def _gate_doc(ctx: ReadContext, key: str) -> None:
    """llm-ignore и restricted — до любого чтения документа. Нет документа — not-found."""
    why = lens_context.doc_refusal(ctx.session, ctx.project_id, key, ctx.policy)
    if why == "not-found":
        raise LookupError(why)
    if why == "llm-ignore" or why == "restricted":
        raise _Refused(why)


def _gate_target(ctx: ReadContext, kind: str, key: str) -> None:
    if kind in ("document", "section"):
        _gate_doc(ctx, key.split("#", 1)[0])
    else:
        _gate(ctx, f"{kind}:{key}")


def _blocked_docs(ctx: ReadContext, keys: Collection[str]) -> set[str]:
    """Ключи документов из списка, которые читать нельзя: ignore, restricted или удалён из БД
    (остался в индексе поиска — его sensitivity не установить)."""
    rows = ctx.session.execute(
        select(DocumentModel.doc_key, DocumentModel.sensitivity).where(
            DocumentModel.project_id == ctx.project_id, DocumentModel.doc_key.in_(keys)
        )
    ).all()
    open_ = {k for k, sens in rows if sens != "restricted"}
    return {
        k for k in keys if k not in open_ or llm_privacy.is_ignored(ctx.policy, f"document:{k}")
    }


def _gate_refs(ctx: ReadContext, refs: Sequence[str]) -> None:
    """Закрыт любой источник — отказ (``lens_context.source_closed``, как у предмета хода)."""
    for ref in refs:
        if (
            why := lens_context.source_closed(ctx.session, ctx.project_id, ref, ctx.policy)
        ) is not None:
            raise _Refused(why)


def _finding_open(ctx: ReadContext, uid: str) -> tuple[str, ...] | None:
    """Источники находки, если все открыты; ``None`` — нет находки или закрыт источник."""
    f = finding_service.get_finding(ctx.session, ctx.project_id, uid)
    if f is None:
        return None
    refs = lens_context.finding_refs(ctx.session, ctx.project_id, f)
    try:
        _gate_refs(ctx, refs)
    except _Refused:
        return None
    return refs


def _code_ignored(ctx: ReadContext, path: str) -> bool:
    return llm_privacy.is_ignored(ctx.policy, f"code:{path}")


def _doc_key_at_path(ctx: ReadContext, path: str | None) -> str | None:
    if not path:
        return None
    return ctx.session.scalar(
        select(DocumentModel.doc_key).where(
            DocumentModel.project_id == ctx.project_id, DocumentModel.path == path
        )
    )


def _gate_path(ctx: ReadContext, path: str | None) -> None:
    """Файл под llm-ignore или документ, лежащий по этому пути, закрыт — отказ."""
    if not path:
        return
    if _code_ignored(ctx, path):
        raise _Refused("llm-ignore")
    if (key := _doc_key_at_path(ctx, path)) is not None:
        _gate_doc(ctx, key)


def _path_blocked(ctx: ReadContext, path: str | None) -> bool:
    try:
        _gate_path(ctx, path)
    except _Refused, LookupError:
        return True
    return False


# --- результат ---------------------------------------------------------------------------


def _shape(ctx: ReadContext, tool: str, args: JsonMapping, d: _Draft) -> ReadResult:
    m = llm_privacy.mask(ctx.policy, d.text)
    text, limit = m.text, ctx.read_tokens * _CHARS_PER_TOKEN
    truncated = len(text) > limit
    if truncated:
        text = text[: max(0, limit - len(_CUT))] + _CUT
    head_of = lens_context.heads(ctx.session, ctx.project_id, [r for _, r in d.refs])
    refs = tuple(SourceRef(k, r, head_of.get(r)) for k, r in dict.fromkeys(d.refs))
    return ReadResult(
        tool,
        args,
        text,
        refs,
        max(1, len(text) // _CHARS_PER_TOKEN) if text else 0,
        truncated=truncated,
        masked=m.hits,
        refused_count=d.refused_count,
        sources=tuple(
            dict.fromkeys(d.sources if d.sources is not None else (r for _, r in d.refs))
        ),
    )


def _runner[A: _Args](
    name: str, model: type[A], impl: Callable[[ReadContext, A], _Draft]
) -> Callable[[ReadContext, JsonMapping], ReadResult]:
    def run(ctx: ReadContext, args: JsonMapping) -> ReadResult:
        try:
            draft = impl(ctx, model.model_validate(args))
        except _Refused as r:
            return ReadResult(name, args, "", (), 0, refused=r.reason)
        except LookupError:
            return ReadResult(name, args, "", (), 0, error="not-found")
        except (ValueError, search_service.SearchIndexMissing) as exc:
            msg = str(exc)[:_ERR_MAX] or type(exc).__name__
            low = msg.lower()
            err = "not-found" if "not found" in low or "не найден" in low else msg
            return ReadResult(name, args, "", (), 0, error=err)
        return _shape(ctx, name, args, draft)

    return run


# --- тулы --------------------------------------------------------------------------------


def _context_get(ctx: ReadContext, a: _ContextGetArgs) -> _Draft:
    kind, key = a.target_kind, a.target_id
    _gate_target(ctx, kind, key)
    data = lens_context.gated_context_get(
        ctx.session, ctx.project_id, kind, key,
        depth=a.depth, token_budget=ctx.read_tokens, policy=ctx.policy,
    )  # fmt: skip
    lines, hidden, shown = [], 0, [f"{kind}:{key}"]
    for c in lens_context.related_cands(data):
        c_kind, _, c_key = c.ref.partition(":")
        try:
            _gate_target(ctx, c_kind, c_key)
        except _Refused, LookupError:
            hidden += 1
            continue
        lines.append(f"- {c.ref}: {c.title or ''} ({c.why})")
        shown.append(c.ref)
    text = lens_context.render_data(data)
    if lines:
        text += "\nсвязи:\n" + "\n".join(lines)
    return _Draft(text, ((kind, f"{kind}:{key}"),), hidden, (*shown, *data["sources"]))


def _ctx_search(ctx: ReadContext, a: _CtxSearchArgs) -> _Draft:
    # Без ensure_index: он перестраивает пустой индекс, то есть пишет.
    res = search_service.search(
        ctx.session,
        project_id=ctx.project_id,
        query=a.query,
        scope=a.scope,
        limit=a.limit,
    )
    hits = [(kind, h) for kind, hs in res["by_kind"].items() for h in hs]
    blocked = _blocked_docs(ctx, [h["ref"] for kind, h in hits if kind == "doc"])
    lines, refs, sources = [], [], list[str]()
    for kind, h in hits:
        ref = f"{_SEARCH_KIND_REF.get(kind, kind)}:{h['ref']}"
        f_refs = _finding_open(ctx, str(h["ref"])) if kind == "finding" else ()
        if (
            (kind == "doc" and h["ref"] in blocked)
            or llm_privacy.is_ignored(ctx.policy, ref)
            or f_refs is None
        ):
            continue
        lines.append(f"- {ref} — {h['title']}: {h['snippet']}")
        refs.append(("search", ref))
        sources += f_refs
    sources += [r for _, r in refs]
    return _Draft(
        "\n".join(lines) or "ничего не найдено", tuple(refs), len(hits) - len(lines), tuple(sources)
    )


def _doc_get(ctx: ReadContext, a: _DocArgs) -> _Draft:
    key = a.doc_key
    _gate_doc(ctx, key)
    d = doc_service.get(ctx.session, ctx.project_id, key)
    if d is None or d.row_id is None:
        raise LookupError(key)
    sections = doc_service.get_sections(ctx.session, d.row_id, project_id=ctx.project_id)
    text = render_fields(
        {
            "doc_key": d.doc_key,
            "title": d.title,
            "type": d.type,
            "status": d.status,
            "owner": d.owner,
            "path": d.path,
            "sections": [f"{s.anchor}: {s.heading}" for s in sections],
        }
    )
    return _Draft(text, (("document", f"document:{key}"),))


def _doc_section_get(ctx: ReadContext, a: _DocSectionArgs) -> _Draft:
    key, anchor = a.doc_key, a.anchor
    _gate_doc(ctx, key)
    d = doc_service.get(ctx.session, ctx.project_id, key)
    if d is None or d.row_id is None:
        raise LookupError(key)
    (sec,) = doc_service.read_sections(ctx.session, d.row_id, [anchor], project_id=ctx.project_id)
    if sec.get("found") is False:
        raise LookupError(anchor)
    return _Draft(f"{sec['heading']}\n{sec['body']}", (("section", f"section:{key}#{anchor}"),))


def _dict_tool[A: _Args](
    kind: str, key_of: Callable[[A], str], load: Callable[[ReadContext, str], Mapping[str, object]]
) -> Callable[[ReadContext, A], _Draft]:
    def impl(ctx: ReadContext, a: A) -> _Draft:
        key = key_of(a)
        _gate(ctx, f"{kind}:{key}")
        return _Draft(render_fields(load(ctx, key)), ((kind, f"{kind}:{key}"),))

    return impl


def _load_question(ctx: ReadContext, key: str) -> Mapping[str, object]:
    q = question_service.get(ctx.session, ctx.project_id, key)
    if q is None:
        raise LookupError(key)
    return question_service.question_to_dict(ctx.session, q)


def _adr_get(ctx: ReadContext, a: _AdrArgs) -> _Draft:
    """ADR с обратными ссылками; ссылки из закрытых документов не называются."""
    key = a.adr_id
    _gate(ctx, f"adr:{key}")
    row = adr_service.get(ctx.session, ctx.project_id, key)
    if row is None:
        raise LookupError(key)
    data = adr_service.adr_to_dict(ctx.session, row, include_backlinks=True)
    docs = data["referenced_by"]["docs"]
    blocked = _blocked_docs(ctx, {d["doc_key"] for d in docs})
    shown = [d for d in docs if d["doc_key"] not in blocked]
    data["referenced_by"]["docs"] = shown
    sources = (f"adr:{key}", *(f"document:{d['doc_key']}" for d in shown))
    return _Draft(render_fields(data), (("adr", f"adr:{key}"),), len(docs) - len(shown), sources)


def _load_task(ctx: ReadContext, key: str) -> Mapping[str, object]:
    t = task_service.get(ctx.session, key, project_id=ctx.project_id)
    if t is None:
        raise LookupError(key)
    return task_to_dict(t, session=ctx.session)


def _load_story(ctx: ReadContext, key: str) -> Mapping[str, object]:
    s = story_service.get(ctx.session, key, project_id=ctx.project_id)
    if s is None:
        raise LookupError(key)
    acc = story_service.list_acceptance(ctx.session, key, project_id=ctx.project_id)
    links = story_service.list_links(ctx.session, key, project_id=ctx.project_id)
    roles = story_service.role_labels(ctx.session, project_id=ctx.project_id, stories=[s])
    return {
        "story_id": s.story_id,
        **roles[s.story_id],
        "narrative": s.narrative,
        "status": s.status,
        "priority": s.priority,
        "acceptance": [f"{'[x]' if a.met else '[ ]'} {a.criterion}" for a in acc],
        "links": [f"{lk.relation} {lk.to_kind}:{lk.to_ref}" for lk in links],
    }


def _finding_get(ctx: ReadContext, a: _FindingArgs) -> _Draft:
    """Находка; гейт — по всем её источникам: файл, payload, названные в тексте документы."""
    key = a.finding_uid
    _gate(ctx, f"finding:{key}")
    f = finding_service.get_finding(ctx.session, ctx.project_id, key)
    if f is None:
        raise LookupError(key)
    refs = lens_context.finding_refs(ctx.session, ctx.project_id, f)
    _gate_refs(ctx, refs)
    return _Draft(
        render_fields(f), (("finding", f"finding:{key}"),), sources=(f"finding:{key}", *refs)
    )


def _relations(ctx: ReadContext, a: _RelationsArgs) -> _Draft:
    ref = a.ref
    kind, _, key = ref.partition(":")
    _gate_target(ctx, kind, key)
    views = relation_service.relations(
        ctx.session, project_id=ctx.project_id, ref=ref, direction=a.direction
    )
    lines, refs, hidden = [], [], 0
    for v in views:
        if v.other is not None:
            try:
                _gate_target(ctx, v.other.kind.value, v.other.key)
            except _Refused, LookupError:
                hidden += 1
                continue
            refs.append((v.other.kind.value, v.other_ref))
        lines.append(f"- {v.label} {v.other_ref}: {v.other_title or ''}")
    return _Draft("\n".join(lines) or "связей нет", tuple(refs), hidden)


def _revision_get(ctx: ReadContext, a: _RevisionArgs) -> _Draft:
    r = revision_service.get(ctx.session, a.revision_id, project_id=ctx.project_id)
    if r is None:
        raise LookupError(a.revision_id)
    # Гейт линзы revision: владелец, метки и ключи диффа; не установить — отказ.
    owner = lens_context.revision_owner(ctx.session, ctx.project_id, r)
    sources = lens_context.revision_refs(ctx.session, ctx.project_id, r, owner)
    _gate_refs(ctx, sources)
    text = render_fields(
        {
            "revision_id": r.revision_id,
            "entity": f"{r.entity_kind.value}#{r.entity_id}",
            "author": r.author,
            "at": r.at,
            "reason": r.reason,
            "diff": r.diff,
        }
    )
    return _Draft(text, (("revision", f"revision:{r.revision_id}"),), sources=sources)


def _revision_list(ctx: ReadContext, a: _RevisionListArgs) -> _Draft:
    kind, ref = a.kind, a.ref
    _gate_target(ctx, kind, ref)
    found = entity_ref.resolve(ctx.session, ctx.project_id, EntityRef(RefKind(kind), ref))
    if found is None:
        raise LookupError(ref)
    revs = revision_service.list_for_entity(
        ctx.session,
        EntityKind(kind),
        found.row_id,
        limit=a.limit,
        project_id=ctx.project_id,
    )
    lines = [
        f"- {r.revision_id} {r.author} {r.at}: {revision_service.diff_preview(r.diff)}"
        for r in revs
    ]
    refs = tuple(("revision", f"revision:{r.revision_id}") for r in revs)
    return _Draft("\n".join(lines) or "ревизий нет", refs, sources=(f"{kind}:{ref}",))


def _event_doc_key(scope_kind: str | None, scope_id: str | None) -> str | None:
    """Ключ документа события: ``doc``/``document`` — scope_id, ``section`` — до ``#``."""
    if not scope_id or scope_kind not in _DOC_SCOPE_KINDS:
        return None
    return scope_id.split("#", 1)[0]


def _activity_list(ctx: ReadContext, a: _ActivityArgs) -> _Draft:
    scope_kind, scope_id = a.scope_kind, a.scope_id
    if (key := _event_doc_key(scope_kind, scope_id)) is not None:
        _gate_doc(ctx, key)
    res = activity_service.list_events(
        ctx.session,
        ctx.project_id,
        scope_kind=scope_kind,
        scope_id=scope_id,
        limit=a.limit,
    )
    items = res["items"]
    keys = {e["id"]: _event_doc_key(e["scope_kind"], e["scope_id"]) for e in items}
    blocked = _blocked_docs(ctx, {k for k in keys.values() if k is not None})
    shown = [e for e in items if keys[e["id"]] not in blocked]
    lines = [
        f"- {e['ts']} {e['kind']} [{e['scope_kind']}:{e['scope_id']}] {e['summary'] or ''}"
        for e in shown
    ]
    refs = tuple(("activity", f"activity:{e['id']}") for e in shown)
    docs = tuple(f"document:{k}" for e in shown if (k := keys[e["id"]]) is not None)
    return _Draft("\n".join(lines) or "событий нет", refs, len(items) - len(shown), docs)


def _drop_ignored_graph(ctx: ReadContext, data: _StructureData, snapshot_id: int) -> int:
    """Рёбра и gaps, чей конец или субъект лежит в файле под llm-ignore; число убранных."""
    s = ctx.session
    paths: dict[str, str] = {
        k: v
        for stmt in (
            select(CodeEntityModel.observed_id, CodeEntityModel.path).where(
                CodeEntityModel.snapshot_id == snapshot_id
            ),
            select(CodeContractModel.contract_id, CodeContractModel.path).where(
                CodeContractModel.snapshot_id == snapshot_id
            ),
        )
        for k, v in s.execute(stmt).all()
    }

    def closed(ref: str) -> bool:
        path = paths.get(ref)
        if path is None and ref.startswith(_CODE_REF_PREFIXES):
            path = ref.partition(":")[2].split("#", 1)[0]
        return path is not None and _path_blocked(ctx, path)

    hidden = 0
    deps = [d for d in data["dependencies"] if not (closed(str(d["from"])) or closed(str(d["to"])))]
    hidden += len(data["dependencies"]) - len(deps)
    data["dependencies"] = deps
    gaps = [
        g
        for g in data["gaps"]
        if not (
            isinstance(refs := g.get("subjectRefs"), list) and any(closed(str(r)) for r in refs)
        )
    ]
    hidden += len(data["gaps"]) - len(gaps)
    data["gaps"] = gaps
    return hidden


def _structure_context(ctx: ReadContext, a: _StructureArgs) -> _Draft:
    path = a.path
    _gate_path(ctx, path)  # и llm-ignore файла, и restricted документа по этому пути
    s = ctx.session
    snap = s.scalars(
        select(CodeStructureSnapshotModel)
        .where(
            CodeStructureSnapshotModel.project_id == ctx.project_id,
            CodeStructureSnapshotModel.trust_tier.in_(tuple(PUBLISHABLE_TRUST)),
        )
        .order_by(CodeStructureSnapshotModel.created.desc())
        .limit(1)
    ).first()
    slug = s.scalar(select(ProjectModel.slug).where(ProjectModel.row_id == ctx.project_id))
    seeds = list(
        s.scalars(
            select(CodeEntityModel.observed_id).where(
                CodeEntityModel.snapshot_id == (snap.row_id if snap else -1),
                CodeEntityModel.path == path,
            )
        )
    )
    if snap is None or slug is None or not seeds:
        raise LookupError(path)
    data = _STRUCTURE.validate_python(
        build_structure_context(
            s,
            ctx.project_id,
            project_slug=slug,
            snapshot_fingerprint=snap.fingerprint,
            scope_refs=seeds,
            budget_tokens=ctx.read_tokens,
        )
    )
    hidden = 0
    for key in ("entities", "contracts"):
        rows = [r for r in data[key] if not _path_blocked(ctx, _str_or_none(r["path"]))]
        hidden += len(data[key]) - len(rows)
        data[key] = rows
    hidden += _drop_ignored_graph(ctx, data, snap.row_id)
    data["suggestedFiles"] = [f for f in data["suggestedFiles"] if not _path_blocked(ctx, f)]
    fields = {
        k: data[k] for k in ("entities", "contracts", "dependencies", "gaps", "suggestedFiles")
    }
    files = {path, *(str(r["path"]) for k in ("entities", "contracts") for r in data[k])}
    sources = tuple(r for f in sorted(files) for r in lens_context.file_refs(s, ctx.project_id, f))
    return _Draft(render_fields(fields), (("code", f"code:{path}"),), hidden, sources)


def _code_excerpt(ctx: ReadContext, a: _CodeArgs) -> _Draft:
    ref = a.ref
    _gate(ctx, f"code:{ref}")
    # Файл, который реально прочтётся, может отличаться от запрошенного пути: гейтим его до чтения.
    path, fragment = question_service.split_code_ref(ref)
    ok, matched, _ = link_service.resolve_code_ref(ctx.session, ctx.project_id, path, fragment)
    if not ok or matched is None:
        raise LookupError(ref)
    _gate_path(ctx, matched)
    root = ctx.session.scalar(
        select(ProjectModel.root_path).where(ProjectModel.row_id == ctx.project_id)
    )
    if not root:
        raise LookupError(ref)
    root_dir = Path(root).resolve()
    try:  # symlink не должен выводить за корень или к закрытому файлу
        real = (root_dir / matched).resolve().relative_to(root_dir)
    except ValueError:
        raise _Refused("llm-ignore") from None
    _gate_path(ctx, real.as_posix())
    found = question_service.code_excerpt(ctx.session, ctx.project_id, ref)
    if found is None:
        raise LookupError(ref)
    ex = _EXCERPT.validate_python(found)
    _gate_path(ctx, ex["path"])
    lines = "\n".join(f"{ln['no']}: {ln['text']}" for ln in ex["lines"])
    sources = lens_context.file_refs(ctx.session, ctx.project_id, ex["path"])
    return _Draft(f"{ex['path']}\n{lines}", (("code", f"code:{ref}"),), sources=sources)


# --- реестр ------------------------------------------------------------------------------


def _s(desc: str, enum: Sequence[str] | None = None) -> ArgSpec:
    spec: ArgSpec = {"type": "string", "description": desc}
    if enum:
        spec["enum"] = list(enum)
    return spec


def _i(desc: str, hi: int) -> ArgSpec:
    return {"type": "integer", "description": desc, "minimum": 1, "maximum": hi}


def _tool[A: _Args](
    name: str,
    desc: str,
    props: dict[str, ArgSpec],
    required: Sequence[str],
    model: type[A],
    impl: Callable[[ReadContext, A], _Draft],
) -> tuple[str, ReadTool]:
    params: ArgsSchema = {
        "type": "object",
        "properties": props,
        "required": list(required),
        "additionalProperties": False,
    }
    return name, ReadTool(name, desc, params, _runner(name, model, impl))


_TOOLS = (
    _tool(
        "context_get", "Пакет контекста сущности: суть и прямые связи.",
        {
            "target_kind": _s("вид сущности", _CONTEXT_KINDS),
            "target_id": _s("ключ сущности"),
            "depth": _s("глубина", ("L0", "L1")),
        },
        ("target_kind", "target_id"), _ContextGetArgs, _context_get,
    ),
    _tool(
        "ctx_search", "Полнотекстовый поиск по проекту.",
        {
            "query": _s("запрос"),
            "scope": _s("вид", ("task", "doc", "story", "adr", "finding", "question")),
            "limit": _i("число попаданий на вид", _SEARCH_MAX),
        },
        ("query",), _CtxSearchArgs, _ctx_search,
    ),
    _tool("doc_get", "Метаданные документа и оглавление.",
          {"doc_key": _s("ключ документа")}, ("doc_key",), _DocArgs, _doc_get),
    _tool("doc_section_get", "Тело секции документа.",
          {"doc_key": _s("ключ документа"), "anchor": _s("якорь секции")},
          ("doc_key", "anchor"), _DocSectionArgs, _doc_section_get),
    _tool("question_get", "Вопрос с вариантами и связями.",
          {"question_id": _s("например Q-012")}, ("question_id",),
          _QuestionArgs,
          _dict_tool("question", lambda a: a.question_id, _load_question)),
    _tool("adr_get", "ADR с обратными ссылками.",
          {"adr_id": _s("например ADR-021")}, ("adr_id",),
          _AdrArgs, _adr_get),
    _tool("task_get", "Задача плана.",
          {"task_id": _s("например ASI-001")}, ("task_id",),
          _TaskArgs,
          _dict_tool("task", lambda a: a.task_id, _load_task)),
    _tool("story_get", "История с критериями приёмки.",
          {"story_id": _s("например US-001")}, ("story_id",),
          _StoryArgs,
          _dict_tool("story", lambda a: a.story_id, _load_story)),
    _tool("finding_get", "Находка по uid.",
          {"finding_uid": _s("uid находки")}, ("finding_uid",),
          _FindingArgs, _finding_get),
    _tool("relations", "Все связи сущности (без тел).",
          {"ref": _s("kind:key"), "direction": _s("направление", ("out", "in", "both"))},
          ("ref",), _RelationsArgs, _relations),
    _tool("revision_get", "Ревизия с диффом.",
          {"revision_id": _s("ULID ревизии")}, ("revision_id",), _RevisionArgs, _revision_get),
    _tool("revision_list", "История ревизий сущности.",
          {"kind": _s("вид", _REVISION_KINDS), "ref": _s("ключ сущности"),
           "limit": _i("сколько", _REVISIONS_MAX)},
          ("kind", "ref"), _RevisionListArgs, _revision_list),
    _tool("activity_list", "Последние события активности.",
          {"scope_kind": _s("task | doc | story | project"), "scope_id": _s("ключ области"),
           "limit": _i("сколько", _ACTIVITY_MAX)},
          (), _ActivityArgs, _activity_list),
    _tool("structure_context", "Срез структуры кода вокруг файла.",
          {"path": _s("путь файла от корня проекта")}, ("path",), _StructureArgs, _structure_context),
    _tool("code_excerpt", "Фрагмент файла: path, path#L1-L20 или path#symbol.",
          {"ref": _s("ссылка на код")}, ("ref",), _CodeArgs, _code_excerpt),
)  # fmt: skip

READ_TOOLS: Final[Mapping[str, ReadTool]] = dict(_TOOLS)


def _check_args(tool: ReadTool, args: JsonMapping) -> None:
    props = tool.params["properties"]
    for key in args:
        if key not in props:
            raise ReadToolError(
                "bad_args", f"{tool.name}: лишний аргумент {key!r}; допустимо: {', '.join(props)}"
            )
    for key in tool.params["required"]:
        if key not in args:
            raise ReadToolError("bad_args", f"{tool.name}: нет обязательного аргумента {key!r}")
    for key, value in args.items():
        spec = props[key]
        is_int = spec["type"] == "integer"
        if not (
            isinstance(value, int) and not isinstance(value, bool)
            if is_int
            else isinstance(value, str)
        ):
            raise ReadToolError("bad_args", f"{tool.name}: {key} должен быть {spec['type']}")
        if "enum" in spec and value not in spec["enum"]:
            raise ReadToolError(
                "bad_args", f"{tool.name}: {key}={value!r}, допустимо: {', '.join(spec['enum'])}"
            )
        if isinstance(value, int) and is_int and not spec["minimum"] <= value <= spec["maximum"]:
            raise ReadToolError(
                "bad_args", f"{tool.name}: {key} от {spec['minimum']} до {spec['maximum']}"
            )
        if isinstance(value, str) and not value.strip():
            raise ReadToolError("bad_args", f"{tool.name}: {key} не может быть пустым")


def call(ctx: ReadContext, name: str, args: JsonMapping, *, allowed: Collection[str]) -> ReadResult:
    tool = READ_TOOLS.get(name)
    if tool is None or name not in allowed:
        raise ReadToolError(
            "unknown_tool", f"неизвестный тул {name!r}; доступны: {', '.join(sorted(allowed))}"
        )
    _check_args(tool, args)
    return tool.run(ctx, args)


def function_defs(names: Collection[str]) -> list[ToolParam]:
    """Описания тулов в формате OpenAI tools для транспорта."""
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": dict(t.params),
            },
        }
        for t in READ_TOOLS.values()
        if t.name in names
    ]
