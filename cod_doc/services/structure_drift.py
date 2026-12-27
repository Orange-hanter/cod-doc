"""Structure drift — separate from DB↔Markdown projection drift.

Findings are structure-specific and are not ingested as ``ai_review`` findings.
Untrusted snapshots must not call these functions.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from sqlalchemy import select

from cod_doc.domain.entities import (
    DocCodeClaimKind,
    DocCodeClaimStatus,
    StructureFindingStatus,
    SuggestionState,
)
from cod_doc.infra.models.structure import (
    DocCodeClaimModel,
    StructureFindingModel,
    StructureLinkSuggestionModel,
    StructureWaiverModel,
)
from cod_doc.services import activity_service
from cod_doc.services.structure_protocol import (
    as_int,
    as_list,
    as_object,
    finding_fingerprint,
    sha256_text,
    stable_id,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from sqlalchemy.orm import Session

    from cod_doc.domain.ids import ProjectId

#: Терминальные статусы: находка закрыта и сама не переоткрывается.
_CLOSED = frozenset({StructureFindingStatus.RESOLVED, StructureFindingStatus.SUPERSEDED})


_PATH_TOKEN_MIN = 3
_UNIQUE_SCORE = 6
_INFERRED_SCORE = 3
_LABEL_SCORE = 5
_PATH_OVERLAP_SCORE = 2
_SIGNATURE_SCORE = 1
_HINT_RULES = frozenset(
    {
        "coverage.function_unexecuted_high_fan_in",
        "coverage.cross_boundary_target_unexecuted",
        "scenario.surviving_contract_mutant",
    }
)


def _normalized(value: object) -> str:
    return re.sub(r"\(\)$", "", str(value or "")).lstrip(".").lower()


def _payload_facts(facts_payload: dict[str, object]) -> dict[str, object]:
    return as_object(facts_payload.get("facts") or {}, label="facts")


def suggest_obligation_links(
    obligations: Sequence[object],
    facts_payload: dict[str, object],
    *,
    limit: int = 5,
) -> list[dict[str, object]]:
    facts = _payload_facts(facts_payload)
    entities = {
        str(item.get("observedId") or item.get("id") or ""): item
        for item in as_list(facts.get("entities"), label="entities")
        if isinstance(item, dict)
    }
    contracts = [
        item
        for item in as_list(facts.get("contracts"), label="contracts")
        if isinstance(item, dict)
    ]
    suggestions: list[dict[str, object]] = []
    for raw in obligations:
        obligation = as_object(raw, label="obligation")
        refs = as_list(obligation.get("contractRefs") or [], label="contractRefs")
        if refs:
            continue
        statement = _normalized(obligation.get("statement"))
        doc_path = _normalized(obligation.get("docRef"))
        candidates: list[dict[str, object]] = []
        for contract in contracts:
            entity = entities.get(str(contract.get("entityRef") or ""))
            label = _normalized(
                (entity or {}).get("label") or (entity or {}).get("name") or contract.get("name")
            )
            score = 0
            reasons: list[str] = []
            if label and re.search(rf"\b{re.escape(label)}\b", statement):
                score += _LABEL_SCORE
                reasons.append("symbol-mentioned")
            entity_path = str((entity or {}).get("path") or "")
            if entity_path and doc_path:
                overlap = any(
                    part and len(part) > _PATH_TOKEN_MIN - 1 and part in entity_path.lower()
                    for part in doc_path.split("/")
                )
                if overlap:
                    score += _PATH_OVERLAP_SCORE
                    reasons.append("document-path-overlap")
            if str(contract.get("kind") or "") in {"signature", "implements", "method"}:
                score += _SIGNATURE_SCORE
                reasons.append("semantic-signature")
            if score <= 0:
                continue
            candidates.append(
                {
                    "contractRef": str(contract.get("id") or ""),
                    "entityRef": str(contract.get("entityRef") or ""),
                    "score": score,
                    "confidence": (
                        "extracted"
                        if score >= _UNIQUE_SCORE
                        else "inferred"
                        if score >= _INFERRED_SCORE
                        else "heuristic"
                    ),
                    "reasons": reasons,
                }
            )
        candidates.sort(
            key=lambda item: (-as_int(item["score"], label="score"), str(item["contractRef"]))
        )
        trimmed = candidates[:limit]
        resolution = "unresolved"
        if len(trimmed) == 1 and as_int(trimmed[0]["score"], label="score") >= _UNIQUE_SCORE:
            resolution = "unique"
        elif trimmed:
            resolution = "ambiguous"
        suggestions.append(
            {
                "obligationRef": str(obligation.get("id") or ""),
                "candidates": trimmed,
                "resolution": resolution,
            }
        )
    suggestions.sort(key=lambda item: str(item["obligationRef"]))
    return suggestions


def compute_structure_drift(
    *,
    facts_payload: dict[str, object],
    assessment_payload: dict[str, object] | None,
    obligations_export: dict[str, object],
    confirmed_claims: Sequence[object] | None = None,
    link_suggestions: Sequence[object] | None = None,
    scope: str = "",
) -> dict[str, object]:
    """Deterministic structure/docs/scenario drift. Not projection drift.

    ``scope`` непустой означает, что снапшот описывает лишь часть репозитория.
    Такой снапшот не вправе утверждать, что контракт отсутствует: он его просто
    не сканировал. Поэтому находки «по отсутствию» заводятся только для
    субъектов, которые партиция действительно видела, а докс-глобальные
    проверки — только на неразбитом прогоне. Иначе каждая из N партиций
    штампует свою копию одной и той же ложной находки.
    """
    facts = _payload_facts(facts_payload)
    provenance = as_object(facts_payload.get("provenance") or {}, label="provenance")
    contract_ids = {
        str(item.get("id") or "")
        for item in as_list(facts.get("contracts"), label="contracts")
        if isinstance(item, dict)
    }
    entity_ids = {
        str(item.get("observedId") or item.get("id") or "")
        for item in as_list(facts.get("entities"), label="entities")
        if isinstance(item, dict)
    }
    obligations = [
        as_object(item, label="obligation")
        for item in as_list(obligations_export.get("obligations"), label="obligations")
    ]
    suggestions = list(link_suggestions or suggest_obligation_links(obligations, facts_payload))
    suggestion_by = {
        str(item.get("obligationRef")): item for item in suggestions if isinstance(item, dict)
    }
    snapshot_fp = str(
        (assessment_payload or {}).get("fingerprint") or facts_payload.get("fingerprint") or ""
    )
    findings: list[dict[str, object]] = []
    stale = _stale_graph_finding(provenance, snapshot_fp)
    if stale is not None:
        findings.append(stale)
    partitioned = bool(scope)
    findings.extend(
        _obligation_findings(
            obligations,
            suggestion_by,
            contract_ids,
            entity_ids,
            snapshot_fp,
            partitioned=partitioned,
        )
    )
    findings.extend(
        _claim_findings(
            confirmed_claims or [],
            contract_ids,
            entity_ids,
            snapshot_fp,
            partitioned=partitioned,
        )
    )
    if assessment_payload:
        findings.extend(_scenario_gap_findings(assessment_payload, snapshot_fp))
        findings.extend(_hint_findings(assessment_payload, snapshot_fp))
    findings.sort(key=lambda item: str(item["fingerprint"]))
    return {
        "version": 1,
        "kind": "structure_drift",
        "factsFingerprint": facts_payload.get("fingerprint"),
        "assessmentFingerprint": (assessment_payload or {}).get("fingerprint"),
        "obligationsRevision": obligations_export.get("revision") or "none",
        "temporalAlignment": (assessment_payload or {}).get("temporalAlignment") or "unknown",
        "findings": findings,
        "linkSuggestions": suggestions,
    }


def _stale_graph_finding(
    provenance: dict[str, object], snapshot_fp: str
) -> dict[str, object] | None:
    if str(provenance.get("graphStatus") or "fresh") == "fresh":
        return None
    return _finding(
        "structure.graph_stale",
        ["structure:graph"],
        priority="info",
        remediation="code",
        summary="Rebuild the structure graph at the pinned commit.",
        evidence=[f"graph-status:{provenance.get('graphStatus')}"],
        missing=["fresh_graph"],
        snapshot_fp=snapshot_fp,
    )


def _obligation_findings(
    obligations: Sequence[object],
    suggestion_by: Mapping[str, object],
    contract_ids: set[str],
    entity_ids: set[str],
    snapshot_fp: str,
    *,
    partitioned: bool = False,
) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    known = contract_ids | entity_ids
    for raw in obligations:
        obligation = as_object(raw, label="obligation")
        if obligation.get("status") != "confirmed":
            continue
        refs = [
            str(item)
            for item in as_list(obligation.get("contractRefs") or [], label="contractRefs")
        ]
        obl_id = str(obligation.get("id") or "")
        if refs and partitioned and not any(ref in known for ref in refs):
            # Ссылка ведёт в чужую партицию — здесь о ней сказать нечего.
            continue
        if not refs:
            if partitioned:
                # Обязательство без ссылок — факт документации, а не кода: на
                # партиционированном прогоне он повторился бы N раз.
                continue
            suggestion = as_object(suggestion_by.get(obl_id) or {}, label="suggestion")
            candidates = as_list(suggestion.get("candidates") or [], label="candidates")
            findings.append(
                _finding(
                    "docs.obligation_unlinked",
                    [obl_id],
                    remediation="claim",
                    summary=f"Confirm a code contract link for {obl_id}.",
                    evidence=[
                        f"candidate:{as_object(c, label='c').get('contractRef')}"
                        for c in candidates
                        if isinstance(c, dict)
                    ],
                    missing=["confirmed_contract_link"],
                    snapshot_fp=snapshot_fp,
                )
            )
        elif not any(ref in contract_ids or ref in entity_ids for ref in refs):
            findings.append(
                _finding(
                    "docs.contract_link_broken",
                    [obl_id, *refs],
                    priority="high",
                    remediation="docs",
                    summary=f"Documented contract link for {obl_id} does not exist in the pinned snapshot.",
                    evidence=[f"obligation:{obl_id}:{obligation.get('contentHash')}"],
                    missing=["existing_contract"],
                    snapshot_fp=snapshot_fp,
                )
            )
    return findings


def _claim_findings(
    confirmed_claims: Sequence[object],
    contract_ids: set[str],
    entity_ids: set[str],
    snapshot_fp: str,
    *,
    partitioned: bool = False,
) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    for raw_claim in confirmed_claims:
        claim = as_object(raw_claim, label="claim")
        if claim.get("status") != "confirmed":
            continue
        subject = str(claim.get("subject_ref") or claim.get("subjectRef") or "")
        kind = str(claim.get("kind") or "")
        exists = (
            subject in entity_ids
            if kind == "entity_exists"
            else subject in contract_ids or subject in entity_ids
        )
        if exists:
            continue
        if partitioned:
            # Партиция не сканировала этот субъект — «не нашли» здесь не
            # означает «исчез». Иначе один подтверждённый claim штампует
            # ложную находку в каждой партиции, кроме своей.
            continue
        findings.append(
            _finding(
                "contract.confirmed_claim_drift",
                [str(claim.get("claim_id") or claim.get("id") or ""), subject],
                priority="high",
                remediation="docs",
                summary=f"Confirmed {kind} claim no longer resolves to observed code.",
                evidence=[f"claim:{claim.get('claim_id')}:{claim.get('content_hash') or ''}"],
                missing=["observed_subject"],
                snapshot_fp=snapshot_fp,
            )
        )
    return findings


def _scenario_gap_findings(
    assessment_payload: dict[str, object], snapshot_fp: str
) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    assessments = as_object(assessment_payload.get("assessments") or {}, label="assessments")
    for raw in as_list(assessments.get("contractScenarios") or [], label="contractScenarios"):
        if not isinstance(raw, dict):
            continue
        scenario = as_object(raw, label="scenario")
        status = str(scenario.get("status") or "")
        if status not in {"missing", "partial"}:
            continue
        findings.append(
            _finding(
                "scenario.must_obligation_gap",
                [
                    str(scenario.get("obligationRef") or ""),
                    *[
                        str(item)
                        for item in as_list(scenario.get("contractRefs") or [], label="cr")
                    ],
                ],
                priority="high" if status == "missing" else "medium",
                remediation="test",
                summary=(
                    f"Scenario {scenario.get('kind')} is {status}: "
                    f"{scenario.get('statusReason') or scenario.get('reason') or status}"
                ),
                evidence=[
                    str(item) for item in as_list(scenario.get("evidence") or [], label="ev")
                ],
                missing=[
                    str(item) for item in as_list(scenario.get("missingEvidence") or [], label="me")
                ],
                snapshot_fp=snapshot_fp,
                discriminator=str(scenario.get("kind") or ""),
            )
        )
    return findings


def _hint_findings(
    assessment_payload: dict[str, object], snapshot_fp: str
) -> list[dict[str, object]]:
    findings: list[dict[str, object]] = []
    for raw in as_list(assessment_payload.get("hints") or [], label="hints"):
        if not isinstance(raw, dict):
            continue
        hint = as_object(raw, label="hint")
        rule = str(hint.get("ruleId") or hint.get("id") or "")
        if rule not in _HINT_RULES:
            continue
        findings.append(
            _finding(
                rule,
                [str(item) for item in as_list(hint.get("subjectRefs") or [], label="sr")],
                priority=str(hint.get("priority") or "medium"),
                remediation=str(hint.get("remediationTarget") or "test"),
                summary=str(hint.get("summary") or rule),
                evidence=[str(item) for item in as_list(hint.get("evidence") or [], label="hev")],
                missing=[
                    str(item) for item in as_list(hint.get("missingEvidence") or [], label="hme")
                ],
                snapshot_fp=snapshot_fp,
            )
        )
    return findings


def _finding(
    rule_id: str,
    subject_refs: Sequence[str],
    *,
    priority: str = "medium",
    remediation: str,
    summary: str,
    evidence: Sequence[str],
    missing: Sequence[str],
    snapshot_fp: str,
    discriminator: str = "",
) -> dict[str, object]:
    refs = sorted({item for item in subject_refs if item})
    # ``discriminator`` разводит находки, у которых совпадают rule_id и
    # subjectRefs, но различается природа (например, вид сценария). В
    # ``subjectRefs`` он не попадает: это идентичность, а не субъект.
    fingerprint = finding_fingerprint(rule_id, [*refs, discriminator] if discriminator else refs)
    return {
        "id": fingerprint,
        "fingerprint": fingerprint,
        "ruleId": rule_id,
        "priority": priority,
        "status": "open",
        "subjectRefs": refs,
        "remediationTarget": remediation,
        "summary": summary,
        "evidence": sorted(set(evidence)),
        "missingEvidence": sorted(set(missing)),
        "firstSeenSnapshot": snapshot_fp,
        "lastSeenSnapshot": snapshot_fp,
        "resolvedBySnapshot": None,
    }


def persist_link_suggestions(
    session: Session,
    project_id: ProjectId,
    suggestions: Sequence[object],
) -> int:
    count = 0
    for raw in suggestions:
        item = as_object(raw, label="suggestion")
        for raw_candidate in as_list(item.get("candidates") or [], label="candidates"):
            if not isinstance(raw_candidate, dict):
                continue
            candidate = as_object(raw_candidate, label="candidate")
            obligation_ref = str(item.get("obligationRef") or "")
            contract_ref = str(candidate.get("contractRef") or "")
            if not obligation_ref or not contract_ref:
                continue
            row = session.execute(
                select(StructureLinkSuggestionModel).where(
                    StructureLinkSuggestionModel.project_id == project_id,
                    StructureLinkSuggestionModel.obligation_ref == obligation_ref,
                    StructureLinkSuggestionModel.contract_ref == contract_ref,
                )
            ).scalar_one_or_none()
            now = datetime.now(UTC)
            reasons = list(as_list(candidate.get("reasons") or [], label="reasons"))
            if row is None:
                session.add(
                    StructureLinkSuggestionModel(
                        project_id=project_id,
                        obligation_ref=obligation_ref,
                        contract_ref=contract_ref,
                        score=as_int(candidate.get("score"), label="score"),
                        confidence=str(candidate.get("confidence") or "heuristic"),
                        reasons_json=reasons,
                        state="pending",
                        created=now,
                        updated=now,
                    )
                )
            elif row.state == "pending":
                row.score = as_int(candidate.get("score"), label="score")
                row.confidence = str(candidate.get("confidence") or "heuristic")
                row.reasons_json = reasons
                row.updated = now
            count += 1
    session.flush()
    return count


def confirm_obligation_link(
    session: Session,
    project_id: ProjectId,
    *,
    obligation_ref: str,
    contract_ref: str,
    author: str,
) -> dict[str, object]:
    now = datetime.now(UTC)
    suggestion = session.execute(
        select(StructureLinkSuggestionModel).where(
            StructureLinkSuggestionModel.project_id == project_id,
            StructureLinkSuggestionModel.obligation_ref == obligation_ref,
            StructureLinkSuggestionModel.contract_ref == contract_ref,
        )
    ).scalar_one_or_none()
    if suggestion is not None:
        suggestion.state = SuggestionState.ACCEPTED
        suggestion.updated = now
    # Срез строки схлопывал ссылки с общим длинным префиксом в один id.
    claim_id = stable_id("claim", obligation_ref, contract_ref)
    existing = session.execute(
        select(DocCodeClaimModel).where(
            DocCodeClaimModel.project_id == project_id,
            DocCodeClaimModel.claim_id == claim_id,
        )
    ).scalar_one_or_none()
    content_hash = sha256_text(f"{obligation_ref}|{contract_ref}")
    if existing is None:
        existing = DocCodeClaimModel(
            project_id=project_id,
            claim_id=claim_id,
            kind=DocCodeClaimKind.EXPORTS,
            status=DocCodeClaimStatus.CONFIRMED,
            content_hash=content_hash,
            subject_ref=contract_ref,
            expected_json={"obligationRef": obligation_ref},
            provenance=author,
            created=now,
            updated=now,
        )
        session.add(existing)
    else:
        existing.status = DocCodeClaimStatus.CONFIRMED
        existing.subject_ref = contract_ref
        existing.updated = now
    session.flush()
    activity_service.emit_for_write(
        session,
        project_id,
        "structure.link_confirmed",
        author,
        scope_kind="doc_code_claim",
        scope_id=claim_id,
        payload={"obligationRef": obligation_ref, "contractRef": contract_ref},
        summary=f"structure link confirmed {obligation_ref} → {contract_ref}",
    )
    return {"claimId": claim_id, "status": "confirmed", "contractRef": contract_ref}


def reconcile_findings(
    session: Session,
    project_id: ProjectId,
    drift: dict[str, object],
    *,
    snapshot_id: int,
    temporal_alignment: str,
    truncated: bool,
    scope: str = "",
) -> list[dict[str, object]]:
    """Свести входящий drift с сохранёнными находками ВНУТРИ одной партиции.

    Снапшот описывает ровно свой ``scope``; про находки других партиций он не
    говорит ничего, поэтому сверка ограничена ``scope``. Иначе частичный
    снапшот «закрывал» бы находки, которых он вообще не рассматривал.

    ``truncated`` означает, что снапшот не покрыл даже собственную партицию:
    часть сущностей отброшена по лимитам, и отсутствие находки во входящем
    drift неотличимо от «до неё не дошли». Такой снапшот закрывать не вправе —
    лечится разбиением на партиции, а не поднятием лимитов.
    """
    incoming = [
        as_object(item, label="finding")
        for item in as_list(drift.get("findings"), label="findings")
    ]
    incoming_by = {str(item["fingerprint"]): item for item in incoming}
    existing_rows = list(
        session.execute(
            select(StructureFindingModel).where(
                StructureFindingModel.project_id == project_id,
                StructureFindingModel.scope == scope,
            )
        ).scalars()
    )
    existing_by = {row.fingerprint: row for row in existing_rows}
    now = datetime.now(UTC)
    can_close = temporal_alignment == "aligned" and not truncated
    out: list[dict[str, object]] = []

    for item in incoming_by.values():
        fp = str(item["fingerprint"])
        row = existing_by.get(fp)
        if row is None:
            row = StructureFindingModel(
                project_id=project_id,
                scope=scope,
                fingerprint=fp,
                rule_id=str(item["ruleId"]),
                status=StructureFindingStatus.OPEN,
                priority=str(item["priority"]),
                subject_refs_json=as_list(item["subjectRefs"], label="subjectRefs"),
                summary=str(item["summary"]),
                remediation_target=str(item["remediationTarget"]),
                evidence_json=as_list(item["evidence"], label="evidence"),
                missing_evidence_json=as_list(item["missingEvidence"], label="missingEvidence"),
                first_seen_snapshot_id=snapshot_id,
                last_seen_snapshot_id=snapshot_id,
                created=now,
                updated=now,
            )
            session.add(row)
            # Строку видно следующим итерациям: повтор того же fingerprint в
            # одном заходе обновит её, а не добавит вторую под UNIQUE.
            existing_by[fp] = row
        else:
            row.summary = str(item["summary"])
            row.priority = str(item["priority"])
            row.subject_refs_json = as_list(item["subjectRefs"], label="subjectRefs")
            row.evidence_json = as_list(item["evidence"], label="evidence")
            row.missing_evidence_json = as_list(item["missingEvidence"], label="missingEvidence")
            row.last_seen_snapshot_id = snapshot_id
            row.updated = now
            if row.status in _CLOSED:
                row.status = StructureFindingStatus.OPEN
                row.resolved_by_snapshot_id = None
        out.append(_row_to_finding(row))

    for row in existing_rows:
        if row.fingerprint in incoming_by:
            continue
        # ``last_seen_snapshot_id`` здесь НЕ трогаем: находки в этом снапшоте не
        # было, значит и «видели» её в прошлый раз. Проставляя его, мы делали
        # вид, что закрывающий снапшот содержал находку, и уводили за собой
        # `referenced` в ретеншн-GC — переставал защищаться снапшот с реальной
        # уликой.
        row.updated = now
        # Терминальные статусы держатся сами по себе: находка, которая уже
        # закрыта и по-прежнему отсутствует в снапшоте, не должна заново
        # уезжать в pending_verify на каждом следующем снапшоте. Переоткрытие
        # живёт в цикле выше — по факту повторного появления fingerprint.
        if row.status in _CLOSED:
            out.append(_row_to_finding(row))
            continue
        if not can_close:
            row.status = StructureFindingStatus.PENDING_VERIFY
        elif row.rule_id == "docs.obligation_unlinked":
            row.status = StructureFindingStatus.SUPERSEDED
        elif row.status == StructureFindingStatus.PENDING_VERIFY:
            row.status = StructureFindingStatus.RESOLVED
            row.resolved_by_snapshot_id = snapshot_id
        else:
            row.status = StructureFindingStatus.PENDING_VERIFY
        out.append(_row_to_finding(row))
    session.flush()
    out.sort(key=lambda item: str(item["fingerprint"]))
    return out


def apply_waivers(
    session: Session,
    project_id: ProjectId,
    findings: Sequence[object],
    *,
    now: datetime | None = None,
) -> list[dict[str, object]]:
    current = now or datetime.now(UTC)
    waivers = list(
        session.execute(
            select(StructureWaiverModel).where(StructureWaiverModel.project_id == project_id)
        ).scalars()
    )
    # Ключ включает партицию: вейвер, выписанный на одну, не имеет права
    # глушить тот же fingerprint в остальных.
    active = {
        (row.scope, row.finding_fingerprint): row
        for row in waivers
        if row.expires_at.replace(tzinfo=row.expires_at.tzinfo or UTC) > current
    }
    out: list[dict[str, object]] = []
    for raw in findings:
        item = as_object(raw, label="finding")
        waiver = active.get((str(item.get("scope") or ""), str(item.get("fingerprint") or "")))
        enriched = dict(item)
        if waiver is not None:
            enriched["suppressed"] = True
            enriched["waiver"] = {
                "owner": waiver.owner,
                "reason": waiver.reason,
                "expiresAt": waiver.expires_at.isoformat(),
            }
        else:
            enriched["suppressed"] = False
        out.append(enriched)
    return out


def upsert_waiver(
    session: Session,
    project_id: ProjectId,
    *,
    finding_fingerprint: str,
    owner: str,
    reason: str,
    expires_at: datetime,
    scope: str = "",
) -> dict[str, object]:
    if not owner.strip() or not reason.strip():
        raise ValueError("waiver owner and reason are required")
    now = datetime.now(UTC)
    # Ключ — (проект, партиция, fingerprint). Без партиции в условии повторный
    # waive того же fingerprint для другой партиции переписывал бы владельца,
    # причину и срок у первого вместо того, чтобы завести второй.
    row = session.execute(
        select(StructureWaiverModel).where(
            StructureWaiverModel.project_id == project_id,
            StructureWaiverModel.scope == scope,
            StructureWaiverModel.finding_fingerprint == finding_fingerprint,
        )
    ).scalar_one_or_none()
    if row is None:
        row = StructureWaiverModel(
            project_id=project_id,
            finding_fingerprint=finding_fingerprint,
            owner=owner,
            reason=reason,
            scope=scope,
            expires_at=expires_at,
            created=now,
        )
        session.add(row)
    else:
        row.owner = owner
        row.reason = reason
        row.expires_at = expires_at
    session.flush()
    activity_service.emit_for_write(
        session,
        project_id,
        "structure.waiver_set",
        owner,
        scope_kind="structure_waiver",
        scope_id=finding_fingerprint,
        payload={
            "scope": scope,
            "reason": reason,
            "expiresAt": expires_at.isoformat(),
        },
        summary=f"structure waiver {finding_fingerprint[:16]} until {expires_at.date()}",
    )
    return {
        "findingFingerprint": finding_fingerprint,
        "owner": owner,
        "reason": reason,
        "expiresAt": expires_at.isoformat(),
        "scope": scope,
    }


def triage_findings(
    findings: Sequence[object],
    *,
    limit: int = 20,
) -> list[dict[str, object]]:
    rank = {"high": 3, "medium": 2, "info": 1, "low": 0}
    visible: list[dict[str, object]] = []
    for raw in findings:
        item = as_object(raw, label="finding")
        if item.get("suppressed"):
            continue
        if str(item.get("status") or "") in _CLOSED:
            continue
        missing = as_list(item.get("missingEvidence") or [], label="missing")
        visible.append(
            {
                **item,
                "explain": [
                    str(item.get("summary") or ""),
                    f"Missing: {', '.join(str(x) for x in missing)}"
                    if missing
                    else "Evidence threshold satisfied.",
                ],
                "nextAction": item.get("remediationTarget"),
            }
        )
    visible.sort(
        key=lambda item: (
            -rank.get(str(item.get("priority") or ""), 0),
            str(item.get("ruleId") or ""),
            str(item.get("fingerprint") or ""),
        )
    )
    return visible[:limit]


def _row_to_finding(row: StructureFindingModel) -> dict[str, object]:
    return {
        "id": row.fingerprint,
        "fingerprint": row.fingerprint,
        "scope": row.scope,
        "ruleId": row.rule_id,
        "priority": row.priority,
        "status": row.status,
        "subjectRefs": list(row.subject_refs_json or []),
        "remediationTarget": row.remediation_target,
        "summary": row.summary,
        "evidence": list(row.evidence_json or []),
        "missingEvidence": list(row.missing_evidence_json or []),
        "firstSeenSnapshot": row.first_seen_snapshot_id,
        "lastSeenSnapshot": row.last_seen_snapshot_id,
        "resolvedBySnapshot": row.resolved_by_snapshot_id,
        "promotedTaskId": row.promoted_task_id,
    }
