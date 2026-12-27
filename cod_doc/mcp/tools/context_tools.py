"""MCP tools: context_get (COD-033) and capabilities (PCA-940)."""

from __future__ import annotations

import inspect
import os
from collections import Counter
from typing import TYPE_CHECKING, NotRequired, TypedDict

from cod_doc.domain.entities import ContextDepth, ContextTargetKind
from cod_doc.domain.json_types import JsonObject, JsonValue
from cod_doc.mcp.tools._db import require_project_id, session_factory
from cod_doc.services.context_types import ContextPayload

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP
    from mcp.server.fastmcp.tools.base import Tool as RegisteredTool
    from mcp.types import Tool


def _active_profile() -> str:
    """Defer import to avoid circular: server depends on context_tools."""
    if profile := os.environ.get("COD_DOC_ACTIVE_PROFILE"):
        return profile
    try:
        from cod_doc.mcp.server import get_active_profile

        return get_active_profile()
    except Exception:
        return "full"


def _parse_args(tool: RegisteredTool, args: dict[str, object]) -> dict[str, object]:
    """Аргументы тула, приведённые к типам его схемой, — как при прямом вызове.

    ``tool.fn`` ждёт уже разобранные значения: строка вместо enum доходила до
    сервиса и падала там ``AttributeError`` (DEBT-098). Незнакомое имя FastMCP
    молча отбрасывает; здесь это ошибка — опечатка не должна терять значение.
    """
    from pydantic import ValidationError as ArgsError

    meta = tool.fn_metadata
    known = [field.alias or name for name, field in meta.arg_model.model_fields.items()]
    problems = [f"{name}: unknown argument" for name in args if name not in known]
    parsed = None
    try:
        parsed = meta.arg_model.model_validate(meta.pre_parse_json(args))
    except ArgsError as exc:
        problems += [
            f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors(include_url=False)
        ]
    if parsed is None or problems:
        raise ValueError(f"{'; '.join(problems)}. {tool.name} takes: {', '.join(known)}")
    return parsed.model_dump_one_level()


class ToolError(TypedDict):
    code: str
    message: str
    hint: str | None
    related_tools: list[str]
    retry_safe: bool


class ToolEnvelope(TypedDict):
    ok: bool
    #: Ответ вызванного тула — форма своя у каждого.
    result: object
    error: ToolError | None


class DefaultProjectPayload(TypedDict):
    default_project: str | None


class OptionalParam(TypedDict):
    name: str
    type: str | list[str] | None
    default: JsonValue
    description: str | None


class ToolDescription(TypedDict):
    """``tool_describe``: у ненайденного тула только первые поля и ``hint``."""

    name: str
    found: bool
    hint: NotRequired[str]
    family: NotRequired[str]
    description: NotRequired[str]
    input_schema: NotRequired[JsonObject]
    required_params: NotRequired[list[str]]
    optional_params: NotRequired[list[OptionalParam]]
    deprecated: NotRequired[bool]
    examples: NotRequired[list[str]]
    related_tools: list[str]


class ChangedTool(TypedDict):
    name: str
    fields_added: list[str]
    fields_removed: list[str]
    required_changed: bool
    description_changed: bool


class ToolsDiffPayload(TypedDict):
    since: str
    snapshot_found: bool
    snapshot_created_utc: str | None
    added: list[str]
    removed: list[str]
    changed: list[ChangedTool]
    hint: NotRequired[str]


class ToolHit(TypedDict):
    name: str
    family: str
    description: str
    required_params: list[str]
    deprecated: bool
    score: int


class CatalogCounts(TypedDict):
    total: int
    families: dict[str, int]


class SkillMenuEntry(TypedDict):
    name: str | None
    description: str | None


class EnumCatalog(TypedDict):
    task_status_canonical: list[str]
    task_status_legacy_aliases: dict[str, str]
    task_type: list[str]
    priority: list[str]
    task_status_all_known: list[str]


class References(TypedDict):
    agents_md: str
    state_machine: str
    skills_root: str
    mcp_integration_doc: str


class SessionInfo(TypedDict):
    default_project: str | None
    shared_server: bool
    default_project_usage: str


class Capabilities(TypedDict):
    cod_doc_version: str
    server_name: str
    tools: CatalogCounts
    skills: list[SkillMenuEntry]
    enums: EnumCatalog
    references: References
    session: SessionInfo
    profile: str


def _param_type(definition: JsonObject, defs: JsonObject) -> str | list[str]:
    """JSON-тип параметра; у enum-параметра он лежит за ``$ref`` в ``$defs``."""

    def resolve(node: JsonValue) -> JsonValue:
        ref = node.get("$ref") if isinstance(node, dict) else None
        return defs.get(ref.rpartition("/")[2]) if isinstance(ref, str) else node

    direct = _type_of(resolve(definition))
    if direct is not None:
        return direct
    options = definition.get("anyOf")
    types = [_type_of(resolve(o)) for o in options] if isinstance(options, list) else []
    return [t for t in types if t is not None]


def _type_of(node: JsonValue) -> str | None:
    found = node.get("type") if isinstance(node, dict) else None
    return found if isinstance(found, str) else None


def _schema_fields(schema: JsonValue) -> tuple[set[str], set[str]]:
    """Имена свойств и обязательных полей JSON Schema тула."""
    if not isinstance(schema, dict):
        return set(), set()
    props = schema.get("properties")
    required = schema.get("required")
    return (
        set(props) if isinstance(props, dict) else set(),
        {str(name) for name in required} if isinstance(required, list) else set(),
    )


def _envelope_error(
    code: str,
    message: str,
    *,
    hint: str | None,
    related_tools: list[str],
    retry_safe: bool,
) -> ToolEnvelope:
    """Build the error half of the PCA-943 envelope."""
    return {
        "ok": False,
        "result": None,
        "error": {
            "code": code,
            "message": message,
            "hint": hint,
            "related_tools": related_tools,
            "retry_safe": retry_safe,
        },
    }


def _tool_family(name: str) -> str:
    """Map tool name → family bucket for capabilities()."""
    # Strict family prefixes — must come before generic split.
    for prefix in (
        "task_doc_",
        "task_checkout",
        "task_release",
        "approval_",
        "assist_",
        "routine_",
        "activity_",
        "revision_",
        "finding_",
        "plan_",
        "story_",
        "link_",
        "run_",
        "skill_",
        "ctx_",
        "curator_",
        "structure_",
        "doc_",
        "task_",
    ):
        if name.startswith(prefix):
            return prefix.rstrip("_") if prefix.endswith("_") else prefix
    return "misc"


def _score_tool(query_terms: set[str], name: str, description: str) -> int:
    """Cheap relevance score for tool_search.

    Higher = better match. Name hits count 3x more than description hits.
    Each unique matching term contributes; we don't reward repeats inside
    a single description (avoids spammy keyword stuffing).
    """
    if not query_terms:
        return 0
    name_lower = name.lower()
    desc_lower = description.lower()
    score = 0
    for term in query_terms:
        if term in name_lower:
            score += 3
        if term in desc_lower:
            score += 1
    return score


def register(mcp: FastMCP) -> None:
    """Register context tools."""

    @mcp.tool()
    def set_default_project(name: str) -> DefaultProjectPayload:
        """Set the session-scoped default project name (PCA-945).

        After this call, ``get_default_project()`` returns ``name``. Future
        tools may consult this default when ``project`` is omitted (the
        auto-resolution rollout is staged across releases — see
        ``cod_doc/mcp/tools/_workspace.py``).

        **Admin-only for agent flow (AGT-010).** Agents using the
        ``--profile agent`` surface pass ``agent_id`` per call to
        ``agent_pick`` — they don't need a workspace state for project.
        These tools remain available under ``--profile standard|full``
        for CLI / web / multi-step admin sessions.

        **Unavailable on a shared server.** Under ``--transport
        streamable-http`` one process serves every local harness, so a
        process-wide default would silently retarget other clients' calls.
        This raises ``ValueError`` there; pass ``project=<slug>`` instead.
        """
        from cod_doc.mcp.tools import _workspace

        _workspace.set_(name)
        return {"default_project": name}

    @mcp.tool()
    def get_default_project() -> DefaultProjectPayload:
        """Return the current session-scoped default project name, or null."""
        from cod_doc.mcp.tools import _workspace

        return {"default_project": _workspace.get()}

    @mcp.tool()
    def clear_default_project() -> DefaultProjectPayload:
        """Clear the session-scoped default project name."""
        from cod_doc.mcp.tools import _workspace

        _workspace.clear()
        return {"default_project": None}

    @mcp.tool()
    def tool_describe(name: str) -> ToolDescription:
        """Return the full contract for one MCP tool (cycle-4 middle layer).

        Fills the gap between ``capabilities()`` (high-level counts) and
        the raw ``tools/list`` (all 102 docstrings). Single call returns
        everything an agent needs to call ``name`` correctly:

            {
              "name": "task_create",
              "family": "task",
              "description": "Create a new DB task under one of three roots.\\n...",
              "input_schema": {<JSON Schema>},
              "required_params": ["project", "title", ...],
              "optional_params": [{"name": "id_prefix", "type": "...", "default": ...}, ...],
              "deprecated": false,
              "examples": [],         # placeholder — populated for future tools
              "related_tools": ["task_get", "task_update_status", ...]
            }

        On unknown ``name`` returns a structured hint with related_tools=[tool_search].
        """
        tools = mcp._tool_manager._tools
        if name not in tools:
            return {
                "name": name,
                "found": False,
                "hint": (
                    f"No such tool: {name!r}. Try tool_search(query=...) "
                    "or capabilities() to discover what's available."
                ),
                "related_tools": ["tool_search", "capabilities"],
            }

        tool = tools[name]
        # FastMCP internal Tool object: schema lives under `.parameters`
        # (JSON Schema dict). Different from the public ``mcp.types.Tool``
        # which uses ``inputSchema``.
        schema = getattr(tool, "parameters", None) or {}
        required = schema.get("required", [])
        props = schema.get("properties", {})
        optional: list[OptionalParam] = [
            {
                "name": pname,
                "type": _param_type(pdef, schema.get("$defs", {})),
                "default": pdef.get("default"),
                "description": pdef.get("description") or pdef.get("title"),
            }
            for pname, pdef in props.items()
            if pname not in required
        ]
        family = _tool_family(name)
        desc = tool.description or ""
        deprecated = "DEPRECATED" in desc.upper()[:80]

        # Crude related-tools heuristic: other tools in the same family.
        related = sorted(n for n in tools if n != name and _tool_family(n) == family)[:5]

        return {
            "name": name,
            "found": True,
            "family": family,
            "description": desc,
            "input_schema": schema,
            "required_params": list(required),
            "optional_params": optional,
            "deprecated": deprecated,
            "examples": [],
            "related_tools": related,
        }

    @mcp.tool()
    async def tool_call_safe(
        tool_name: str,
        args: dict[str, object] | None = None,
    ) -> ToolEnvelope:
        """Call any MCP tool and return a uniform envelope (PCA-943).

        **Admin-only for agent flow (AGT-010).** Agents using the
        ``--profile agent`` surface get unified error shapes natively
        from ``agent_pick`` / ``agent_complete`` / ``agent_report`` /
        ``agent_release`` (each returns ``{ok, ...}`` with a ``hint``
        on failure). This proxy is for admin sessions calling raw
        CRUD tools that don't share that contract.


        Wraps the named tool so the caller gets ONE error shape across
        the whole surface instead of writing 5 different handlers:

            {
              "ok": bool,
              "result": <whatever the tool returned> | null,
              "error": {
                "code": "not_found" | "validation" | "duplicate" |
                        "conflict" | "locked" | "transition_invalid" |
                        "internal",
                "message": str,
                "hint": str | null,
                "related_tools": list[str],
                "retry_safe": bool
              } | null
            }

        Use cases: agent shells that want unified retry/fallback logic.
        Existing direct-call paths are unchanged (per acceptance the goal
        is "agent doesn't have to write 4–5 handlers" — this proxy gives
        them one without touching the wire contract of 97 other tools).

        ``conflict`` — a unique constraint was hit: an explicit ``task_id``
        already taken (hint names ``next_free_id``) or a raw DB
        ``IntegrityError``. Not retry-safe: the same args collide again.

        ``args`` is the kwargs dict you'd pass directly to ``tool_name``; it is
        checked against the same schema. A missing, unknown or malformed
        argument is ``validation`` and the tool does not run.
        """
        from sqlalchemy.exc import IntegrityError

        from cod_doc.services.task_service import (
            DuplicateTaskError,
            DuplicateTaskIdError,
            TaskAlreadyDoneError,
            TaskBlockedError,
            TaskNotFoundError,
        )
        from cod_doc.services.task_status_machine import StatusTransitionError
        from cod_doc.services.validation import ValidationError

        if tool_name not in mcp._tool_manager._tools:
            return {
                "ok": False,
                "result": None,
                "error": {
                    "code": "tool_not_found",
                    "message": f"No such MCP tool: {tool_name!r}",
                    "hint": "Call tool_search(query=...) or capabilities() to discover tools.",
                    "related_tools": ["tool_search", "capabilities"],
                    "retry_safe": False,
                },
            }

        target = mcp._tool_manager._tools[tool_name]
        try:
            result = target.fn(**_parse_args(target, args or {}))
            # ADO-066: каталог смешанный — часть тулов async (capabilities,
            # tool_search, tools_diff). Синхронный вызов вернул бы корутину, и
            # в конверт уехал бы <coroutine object> вместо результата.
            if inspect.isawaitable(result):
                result = await result
            return {"ok": True, "result": result, "error": None}
        except TaskNotFoundError as exc:
            return _envelope_error(
                "not_found",
                str(exc),
                hint="Verify task_id via task_list or task_find_duplicate(title=...).",
                related_tools=["task_list", "task_find_duplicate"],
                retry_safe=False,
            )
        except DuplicateTaskError as exc:
            return _envelope_error(
                "duplicate",
                str(exc),
                hint="Pass allow_duplicate=True to override, or update the existing task.",
                related_tools=["task_find_duplicate", "task_update_status"],
                retry_safe=False,
            )
        except TaskAlreadyDoneError as exc:
            return _envelope_error(
                "already_done",
                str(exc),
                hint="The task is already in 'done' status — no further action needed.",
                related_tools=["task_get"],
                retry_safe=False,
            )
        except TaskBlockedError as exc:
            return _envelope_error(
                "blocked",
                str(exc),
                hint="Close blocking dependencies first, then retry task_complete.",
                related_tools=["task_list_blocked", "plan_ready"],
                retry_safe=False,
            )
        except StatusTransitionError as exc:
            return _envelope_error(
                "transition_invalid",
                str(exc),
                hint=(
                    "See cod_doc/services/task_status_machine.py for the legal "
                    "transition graph (skill task-standard)."
                ),
                related_tools=["task_get", "capabilities"],
                retry_safe=False,
            )
        except ValidationError as exc:
            return _envelope_error(
                "validation",
                str(exc),
                hint="Inspect the failing field and retry with corrected args.",
                related_tools=["capabilities"],
                retry_safe=False,
            )
        except DuplicateTaskIdError as exc:
            return _envelope_error(
                "conflict",
                str(exc),
                hint=f"Retry with task_id={exc.next_free_id!r}, or omit task_id to auto-number.",
                related_tools=["task_list"],
                retry_safe=False,
            )
        except IntegrityError as exc:
            # str(exc) несёт SQL-выражение и параметры; orig — только текст драйвера.
            return _envelope_error(
                "conflict",
                str(exc.orig),
                hint="A unique constraint was violated — change the conflicting key and retry.",
                related_tools=[],
                retry_safe=False,
            )
        except (LookupError, ValueError) as exc:
            return _envelope_error(
                "validation",
                str(exc),
                hint=None,
                related_tools=[],
                retry_safe=False,
            )
        except Exception as exc:  # last-resort
            return _envelope_error(
                "internal",
                f"{type(exc).__name__}: {exc}",
                hint="Server-side error — check logs.",
                related_tools=[],
                retry_safe=True,
            )

    @mcp.tool()
    async def tools_diff(since: str = "HEAD") -> ToolsDiffPayload:
        """Diff the current MCP catalog against a named snapshot (PCA-950).

        Snapshots live in ``.cod-doc/tool_snapshots/<name>.json`` and are
        written by ``scripts/snapshot_tools.py`` (intended to run from CI on
        release-tag commits). For integrators caching the MCP schema between
        sessions: one call surfaces ``{added, removed, changed}``.

        Returns
        -------
        ``{
            "since": "<name>",
            "snapshot_found": bool,
            "snapshot_created_utc": ... | null,
            "added":   [tool_name, ...],   # in current but not snapshot
            "removed": [tool_name, ...],   # in snapshot but not current
            "changed": [
              {"name": ..., "fields_added": [...], "fields_removed": [...],
               "required_changed": bool, "description_changed": bool}
            ]
          }``
        """
        import json
        from pathlib import Path

        snapshot_dir = Path(__file__).resolve().parents[3] / ".cod-doc" / "tool_snapshots"
        snap_path = snapshot_dir / f"{since}.json"
        if not snap_path.exists():
            return {
                "since": since,
                "snapshot_found": False,
                "snapshot_created_utc": None,
                "added": [],
                "removed": [],
                "changed": [],
                "hint": (
                    f"No snapshot at {snap_path}. Run "
                    f"`python -m scripts.snapshot_tools --name {since}` first."
                ),
            }

        snap_data = json.loads(snap_path.read_text(encoding="utf-8"))
        snap_tools: dict[str, JsonObject] = {
            str(t["name"]): t
            for t in snap_data.get("tools", [])
            if isinstance(t, dict) and "name" in t
        }

        current: dict[str, JsonObject] = {
            t.name: {
                "name": t.name,
                "description": t.description or "",
                "input_schema": t.inputSchema,
            }
            for t in await mcp.list_tools()
        }

        added = sorted(set(current) - set(snap_tools))
        removed = sorted(set(snap_tools) - set(current))
        changed: list[ChangedTool] = []
        for name in sorted(set(current) & set(snap_tools)):
            cur = current[name]
            snap = snap_tools[name]
            cur_props, cur_req = _schema_fields(cur["input_schema"])
            snap_props, snap_req = _schema_fields(snap.get("input_schema"))
            fields_added = sorted(cur_props - snap_props)
            fields_removed = sorted(snap_props - cur_props)
            required_changed = cur_req != snap_req
            desc_changed = cur["description"] != snap["description"]
            if fields_added or fields_removed or required_changed or desc_changed:
                changed.append(
                    {
                        "name": name,
                        "fields_added": fields_added,
                        "fields_removed": fields_removed,
                        "required_changed": required_changed,
                        "description_changed": desc_changed,
                    }
                )

        return {
            "since": since,
            "snapshot_found": True,
            "snapshot_created_utc": snap_data.get("created_utc"),
            "added": added,
            "removed": removed,
            "changed": changed,
        }

    @mcp.tool()
    async def tool_search(
        query: str,
        limit: int = 3,
        family: str | None = None,
    ) -> list[ToolHit]:
        """Semantic-lite discovery across the MCP catalog (PCA-942).

        For a cold-start agent: typing a natural-language query (e.g.
        ``"close a task with reason"``) returns the top ``limit``
        candidates with name + short description + required params +
        family + deprecated flag. Saves 2–3 wrong tool picks per session.

        Scoring: case-insensitive substring match on each whitespace-split
        token of ``query`` — name hits weighted 3x, description hits 1x.
        Cheap and deterministic; no embedding lookups.

        ``family`` (optional) restricts to a prefix bucket (same names as
        in capabilities().tools.families, e.g. "task", "plan", "doc").
        """
        terms = {t.lower() for t in query.split() if len(t) >= 2}
        all_tools = await mcp.list_tools()

        scored: list[tuple[int, Tool]] = []
        for tool in all_tools:
            fam = _tool_family(tool.name)
            if family is not None and fam != family:
                continue
            score = _score_tool(terms, tool.name, tool.description or "")
            if score > 0:
                scored.append((score, tool))

        scored.sort(key=lambda x: (-x[0], x[1].name))
        results: list[ToolHit] = []
        for score, tool in scored[:limit]:
            desc = (tool.description or "").strip()
            # First line of description as one-liner; full text via tools/list.
            one_line = desc.split("\n", 1)[0] if desc else ""
            required = tool.inputSchema.get("required", [])
            deprecated = "DEPRECATED" in desc.upper()[:80]
            results.append(
                {
                    "name": tool.name,
                    "family": _tool_family(tool.name),
                    "description": one_line,
                    "required_params": list(required),
                    "deprecated": deprecated,
                    "score": score,
                }
            )
        return results

    @mcp.tool()
    async def capabilities() -> Capabilities:
        """Self-describing server snapshot for fresh agent sessions (PCA-940).

        Single-call bootstrap — replaces the cold-start round-trip of
        ``skill_list`` + ``list_projects`` + reading 93 tool docstrings.

        Returns
        -------
        ``{
            "cod_doc_version": "1.1.0",
            "server_name": "COD-DOC",
            "tools": {"total": 94, "families": {"task": 13, ...}},
            "skills": [{"name": ..., "description": ...}, ...],
            "enums": {
                "task_status": ["backlog", "todo", "in_progress", ...],
                "task_type": ["feature", "bug", ...],
                "priority": ["critical", "high", "medium", "low"],
                "task_status_legacy_aliases": {"pending": "todo", ...},
            },
            "references": {
                "agents_md": "AGENTS.md",
                "state_machine": "cod_doc/services/task_status_machine.py",
                "skills_root": "cod_doc/skills/",
                "mcp_integration_doc": "docs/mcp-integration.md",
            }
        }``
        """
        from cod_doc import __version__ as version
        from cod_doc.domain.entities import Priority, TaskStatus, TaskType
        from cod_doc.mcp.tools import _workspace
        from cod_doc.mcp.tools.skill_tools import iter_skill_records
        from cod_doc.services.task_status_machine import (
            _LEGACY_ALIASES,
            ALLOWED_TRANSITIONS,
        )

        all_tools = await mcp.list_tools()
        family_counts = Counter(_tool_family(t.name) for t in all_tools)
        shared_server = _workspace.is_shared()

        canonical_statuses = sorted(
            set(ALLOWED_TRANSITIONS.keys())
            | {dst for dsts in ALLOWED_TRANSITIONS.values() for dst in dsts}
        )

        return {
            "cod_doc_version": version,
            "server_name": "COD-DOC",
            "tools": {
                "total": len(all_tools),
                "families": dict(sorted(family_counts.items())),
            },
            "skills": [
                {"name": r.get("name"), "description": r.get("description")}
                for r in iter_skill_records()
            ],
            "enums": {
                "task_status_canonical": canonical_statuses,
                "task_status_legacy_aliases": dict(_LEGACY_ALIASES),
                "task_type": sorted(t.value for t in TaskType),
                "priority": [p.value for p in Priority],
                # TaskStatus enum members (canonical + legacy) — agent can
                # validate any status string against this superset.
                "task_status_all_known": sorted(s.value for s in TaskStatus),
            },
            "references": {
                "agents_md": "AGENTS.md",
                "state_machine": "cod_doc/services/task_status_machine.py",
                "skills_root": "cod_doc/skills/",
                "mcp_integration_doc": "docs/mcp-integration.md",
            },
            "session": {
                "default_project": _workspace.get(),
                "shared_server": shared_server,
                "default_project_usage": (
                    "unavailable: this server is shared by every local harness "
                    "over HTTP, so `project` is required on every DB-backed "
                    "tool call."
                    if shared_server
                    else "set via set_default_project(name=...). Then pass "
                    "project='' on subsequent DB-tool calls to auto-fall-back "
                    "to this default (cycle-4)."
                ),
            },
            "profile": _active_profile(),
        }

    @mcp.tool()
    def context_get(
        project: str,
        target_kind: ContextTargetKind,
        target_id: str,
        depth: ContextDepth = ContextDepth.L1,
        token_budget: int = 8000,
    ) -> ContextPayload:
        """Assemble minimal-sufficient context for the given target.

        Parameters
        ----------
        project:     Project slug.
        target_kind: One of ``document``, ``task``, ``plan``, ``module``, ``question``,
                     ``adr``, ``story``.
        target_id:   Identifier within the target kind:
                     - document → doc_key (e.g. ``modules/M1-auth/overview``)
                     - task     → task_id (e.g. ``AUTH-025``)
                     - plan     → plan scope (e.g. ``M1-auth-module``)
                     - module   → module_id (e.g. ``M1-auth``)
                     - question → question_id (e.g. ``Q-012``)
                     - adr      → adr_id (e.g. ``ADR-021``)
                     - story    → story_id (e.g. ``US-023``)
        depth:       ``L0`` (metadata only) | ``L1`` (body + direct relations).
                     L2 of a story adds ADRs, commits and documents of its
                     tasks; L2/L3 for question/adr degrade to L1.
        token_budget: Approximate token ceiling (default 8000).

        ``core.master_stale`` (рядом с ``core.master_excerpt``, читаемым с диска):
        ``true`` — MASTER.md дрейфует от БД, выдержке доверять нельзя.

        story: ``core.criteria[].scenarios`` — сценарии, что проверяют критерий;
        ``related.scenarios`` — проверяющие историю целиком. ``status`` —
        намерение (draft | confirmed), retired не отдаются; ``evidence`` пока null.
        ``related.tasks`` — задачи истории со ``status`` и ``type``, открытые первыми;
        ``blocked_by`` — незакрытые задачи, которых ждёт открытая.
        ``related.questions`` — открытые и решённые (``resolution``) вопросы на
        историю, её критерии и задачи. ``why`` —
        ``task:implemented_by``, ``question:about:task:<id>``.
        ``related.design`` — макеты истории (``why`` — ``design:designed_in``) и её
        критериев (``design:designed_in:criterion:<ref>``) с ``note`` связи.

        story L2: ``related.adrs`` (``why`` — ``adr:via_task:<id>``), ``related.commits``
        (``commit:<id>``, последние 20, свежие первыми) и документы задач в
        ``related.documents`` (``doc:via_task:<id>``, тело — ``task_doc_get``);
        ``related.vision`` — разделы, из которых история выведена (``derived_from``), с
        ``excerpt``. Не влезло целиком — ``meta.effective_depth`` = ``L1``.
        Открытые задачи несут ``description`` и ``acceptance``, отдельный
        ``task_get`` нужен только при ``texts_truncated`` = ``true``.

        story / question / adr: слот ``related``, урезанный бюджетом, назван в
        ``meta.related_total`` с общим числом связей, ``meta.truncated`` — ``true``.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import context_service

        SessionFactory, entry = session_factory(project)
        with transactional(SessionFactory) as session:
            project_id = require_project_id(session, project)

            return context_service.context_get(
                session=session,
                project_id=project_id,
                target_kind=target_kind,
                target_id=target_id,
                depth=depth,
                token_budget=token_budget,
                master_content=context_service.read_master(entry.master_path),
            )
