"""MCP tools: scenario.* — test-scenario authoring ([RFC 24 §9], TSC-007).

This family **writes intentions**: what should be true, in the RFC's own
scenario vocabulary. It is not the evidence surface. RFC 24 §14 reserves
``structure_get`` / ``structure_context`` / ``structure_drift`` /
``structure_scenarios`` / ``structure_diff`` for the producer side, where
``structure_scenarios`` (STR-004) **reads intention ⨝ evidence**. The two
coexist; no name reserved for STR-* is consumed here.

Coverage verdicts (``covered | partial | missing | unverifiable``) are not
accepted by any tool in this file — they are derived from producer evidence
and live in ``scenario_assessment`` (STR-002).

Exposed under the ``standard``/``full`` profiles only — ``minimal`` and
``agent`` are explicit allowlists in ``cod_doc/mcp/profiles.py``, so these
names never leak into them.

Activity events (ADO-040): every write goes through ``scenario_service``,
which emits in the same transaction. The wrappers deliberately do NOT emit a
second event.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, TypedDict

from cod_doc.domain.entities import (
    ScenarioKind,
    ScenarioLinkKind,
    ScenarioProvenance,
    ScenarioRelation,
    ScenarioStatus,
)
from cod_doc.mcp.tools._db import require_project_id, session_factory
from cod_doc.mcp.tools._params import one_of
from cod_doc.services.scenario_service import ScenarioCoveragePayload
from cod_doc.services.story_verification_service import ConfirmationPayload, RunResultPayload

# Рантайм-импорт: FastMCP строит JSON-схему тула из аннотаций, enum'ы дают
# в ней `enum` со значениями (RFC 39, фаза 0). В TYPE_CHECKING схема бы сломалась.

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP

    from cod_doc.domain.entities import Scenario


class ScenarioPayload(TypedDict):
    scenario_id: str
    title: str
    kind: ScenarioKind
    status: ScenarioStatus
    provenance: ScenarioProvenance
    group_key: str
    doc_key: str | None
    section_anchor: str | None
    preconditions: str
    expected: str
    notes: str | None
    position: int


class ScenarioEdgePayload(TypedDict):
    to_kind: ScenarioLinkKind
    to_ref: str
    relation: ScenarioRelation


class ScenarioDetailPayload(ScenarioPayload):
    steps: list[str]
    links: list[ScenarioEdgePayload]
    confirmation: ConfirmationPayload | None
    last_result: RunResultPayload | None


class ScenarioExportPayload(TypedDict):
    path: str
    written: bool
    document_id: int | None


def _serialize(scenario: Scenario) -> ScenarioPayload:
    """Self-sufficient scenario payload (no follow-up call needed for the basics)."""
    return {
        "scenario_id": scenario.scenario_id,
        "title": scenario.title,
        "kind": scenario.kind,
        "status": scenario.status,
        "provenance": scenario.provenance,
        "group_key": scenario.group_key,
        "doc_key": scenario.doc_key,
        "section_anchor": scenario.section_anchor,
        "preconditions": scenario.preconditions,
        "expected": scenario.expected,
        "notes": scenario.notes,
        "position": scenario.position,
    }


def _refuse_confirming(status: str, scenario_id: str, project: str | None) -> None:
    """COR-046: автора в MCP называет вызывающий, поэтому отказ — при любом ``author``."""
    if status == "confirmed":
        raise ValueError(
            "`confirmed` ставит человек: "
            f"cod-doc scenario confirm {scenario_id} -p {project} --author human:<имя>"
        )


def register(mcp: FastMCP) -> None:
    """Register scenario.* tools on the given FastMCP instance."""

    @mcp.tool(name="scenario_create")
    def scenario_create(
        title: str,
        kind: Annotated[str, one_of(ScenarioKind)],
        preconditions: str,
        expected: str,
        steps: list[str],
        project: str | None = None,
        group_key: str | None = None,
        doc_key: str | None = None,
        section_anchor: str | None = None,
        notes: str | None = None,
        author: str = "mcp",
    ) -> ScenarioPayload:
        """Author one test scenario.

        kind: happy_path | error_path | boundary_value | invariant | integration
        (RFC 24 §9 — the vocabulary is fixed, do not invent values).

        Either group_key or doc_key is required; with doc_key the group
        defaults to the document's basename, which is the projection filename.
        Anchor scenarios on the capability document that states the obligation.

        Status starts at `draft`. Coverage is NOT set here and cannot be:
        whether a test proves this scenario is producer-derived evidence.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import scenario_service, validation

        validation.validate_scenario_kind(kind)

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            created = scenario_service.create(
                session,
                project_id=project_id,
                title=title,
                kind=ScenarioKind(kind),
                preconditions=preconditions,
                expected=expected,
                steps=steps,
                group_key=group_key,
                doc_key=doc_key,
                section_anchor=section_anchor,
                notes=notes,
                author=author,
            )
            return _serialize(created)

    @mcp.tool(name="scenario_get")
    def scenario_get(scenario_id: str, project: str | None = None) -> ScenarioDetailPayload | None:
        """Get one scenario with its steps and links. Returns null if not found.

        ``confirmation`` — who confirmed the text and whether that still holds
        (``previous_text`` — the confirmed text if it was edited since);
        ``last_result`` — what a human saw last: passed | failed, ``outdated`` when
        the text has changed since. Both are null for a retired scenario.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import scenario_service
        from cod_doc.services import story_verification_service as verification

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            found = scenario_service.get(session, project_id, scenario_id)
            if found is None or found.row_id is None:
                return None
            steps = [s.text for s in scenario_service.list_steps(session, found.row_id)]
            links: list[ScenarioEdgePayload] = [
                {"to_kind": link.to_kind, "to_ref": link.to_ref, "relation": link.relation}
                for link in scenario_service.list_links(session, found.row_id)
            ]
            check = verification.scenario(
                session, project_id=project_id, scenario_id=found.scenario_id
            )
            return {
                **_serialize(found),
                "steps": steps,
                "links": links,
                **verification.scenario_to_dict(check),
            }

    @mcp.tool(name="scenario_list")
    def scenario_list(
        project: str | None = None,
        group_key: str | None = None,
    ) -> list[ScenarioPayload]:
        """List scenarios, optionally narrowed to one group."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import scenario_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            scenarios = (
                scenario_service.list_for_group(session, project_id, group_key)
                if group_key
                else scenario_service.list_for_project(session, project_id)
            )
            return [_serialize(s) for s in scenarios]

    @mcp.tool(name="scenario_update")
    def scenario_update(
        scenario_id: str,
        project: str | None = None,
        title: str | None = None,
        kind: Annotated[str, one_of(ScenarioKind)] | None = None,
        preconditions: str | None = None,
        expected: str | None = None,
        notes: str | None = None,
        status: Annotated[str, one_of(ScenarioStatus)] | None = None,
        section_anchor: str | None = None,
        author: str = "mcp",
    ) -> ScenarioPayload:
        """Patch the given fields; everything else is left alone.

        status: draft. `confirmed` is a human's decision and is refused here:
        `cod-doc scenario confirm <ID> --author human:<name>`. Editing title,
        preconditions or expected of a confirmed scenario returns it to draft.
        Use `scenario_retire` for retirement. Passing an RFC 24 §9 coverage
        verdict here is rejected with SCV-003.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import scenario_service, validation

        # Validate before coercing: a coverage verdict must fail with SCV-003's
        # explanation, not with a bare "not a valid ScenarioStatus".
        if status is not None:
            validation.validate_scenario_status(status)
            _refuse_confirming(status, scenario_id, project)
        if kind is not None:
            validation.validate_scenario_kind(kind)

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            updated = scenario_service.update(
                session,
                project_id=project_id,
                scenario_id=scenario_id,
                author=author,
                title=title,
                kind=ScenarioKind(kind) if kind else None,
                preconditions=preconditions,
                expected=expected,
                notes=notes,
                status=ScenarioStatus(status) if status else None,
                section_anchor=section_anchor,
            )
            return _serialize(updated)

    @mcp.tool(name="scenario_retire")
    def scenario_retire(
        scenario_id: str,
        project: str | None = None,
        author: str = "mcp",
        reason: str | None = None,
    ) -> ScenarioPayload:
        """Retire a scenario. The row and its id are kept; ids are never reused."""
        from cod_doc.infra.db import transactional
        from cod_doc.services import scenario_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            retired = scenario_service.retire(
                session,
                project_id=project_id,
                scenario_id=scenario_id,
                author=author,
                reason=reason,
            )
            return _serialize(retired)

    @mcp.tool(name="scenario_set_steps")
    def scenario_set_steps(
        scenario_id: str,
        steps: list[str],
        project: str | None = None,
        author: str = "mcp",
    ) -> list[str]:
        """Replace every step of the scenario, renumbering from the start.

        One action per step, in order. A changed list returns a confirmed
        scenario to draft. Steps are actions, not assertions —
        the assertion belongs in `expected`.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import scenario_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            saved = scenario_service.set_steps(
                session,
                project_id=project_id,
                scenario_id=scenario_id,
                steps=steps,
                author=author,
            )
            return [s.text for s in saved]

    @mcp.tool(name="scenario_link")
    def scenario_link(
        scenario_id: str,
        to_kind: ScenarioLinkKind,
        to_ref: str,
        relation: ScenarioRelation,
        project: str | None = None,
        author: str = "mcp",
        detach: bool = False,
    ) -> dict[str, object]:
        """Attach (or, with detach=true, remove) one scenario edge.

        to_kind: task | story | document | criterion
          (`criterion` refs a story acceptance row as `<STORY-ID>#<position>`).
        relation: verifies | specified_in | exercised_by

        Targets are checked for shape, not existence: a scenario is usually
        written before the task that implements it.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import scenario_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            if detach:
                removed = scenario_service.unlink(
                    session,
                    project_id=project_id,
                    scenario_id=scenario_id,
                    to_kind=ScenarioLinkKind(to_kind),
                    to_ref=to_ref,
                    relation=ScenarioRelation(relation),
                    author=author,
                )
                return {"scenario_id": scenario_id, "detached": removed}
            scenario_service.link(
                session,
                project_id=project_id,
                scenario_id=scenario_id,
                to_kind=ScenarioLinkKind(to_kind),
                to_ref=to_ref,
                relation=ScenarioRelation(relation),
                author=author,
            )
            return {"scenario_id": scenario_id, "attached": True}

    @mcp.tool(name="scenario_export")
    def scenario_export(
        project: str | None = None,
        group_key: str | None = None,
        force: bool = False,
        dry_run: bool = False,
        author: str = "mcp",
    ) -> list[ScenarioExportPayload]:
        """Write docs/system/scenarios/<group>.md from the scenarios in the DB.

        Markdown is the artefact, the tables are the source. A file that was
        edited by hand is refused rather than overwritten — fix the scenarios
        and re-export, or run `doc import` to take the edit back into the DB.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import scenario_service

        sf, entry = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            if group_key:
                results = [
                    scenario_service.export_group(
                        session,
                        project_id=project_id,
                        group_key=group_key,
                        root_path=entry.root,
                        author=author,
                        force=force,
                        dry_run=dry_run,
                    )
                ]
            else:
                results = scenario_service.export_all(
                    session,
                    project_id=project_id,
                    root_path=entry.root,
                    author=author,
                    force=force,
                    dry_run=dry_run,
                )
            return [
                {"path": str(r.path), "written": r.written, "document_id": r.document_id}
                for r in results
            ]

    @mcp.tool(name="scenario_coverage")
    def scenario_coverage(
        project: str | None = None,
        group_key: str | None = None,
    ) -> list[ScenarioCoveragePayload]:
        """Authoring coverage per group — how much has been written down.

        NOT test coverage. Whether a test proves a scenario is RFC 24 §9
        evidence produced elsewhere and is deliberately absent from this
        payload.
        """
        from cod_doc.infra.db import transactional
        from cod_doc.services import scenario_service

        sf, _ = session_factory(project)
        with transactional(sf) as session:
            project_id = require_project_id(session, project)
            report = (
                [scenario_service.group_coverage(session, project_id, group_key)]
                if group_key
                else scenario_service.project_coverage(session, project_id)
            )
            return [c.to_payload() for c in report]
