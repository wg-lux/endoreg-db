"""Explicit, revision-bound review of local text evidence. No clinical writes."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from django.contrib.auth.models import User
from lx_dtypes.models.contracts.finding_extraction import (
    ClassificationRecommendation,
    FindingRecommendation,
    FindingRecommendationIdentity,
    FindingReview,
    FindingReviewEvent,
    FindingTextRule,
)
from lx_dtypes.models.contracts.knowledge_base import KnowledgeBaseIdentity
from lx_dtypes.models.contracts.knowledge_base_graph import (
    build_examination_reporting_context,
    build_knowledge_base_graph_snapshot,
)
from lx_dtypes.models.contracts.report_draft import PatientExaminationReportDraft
from lx_dtypes.terminology.terminology_loader import load_module_kb

from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.report.finding_feedback import FindingFeedback
from endoreg_db.services.reports.finding_extraction import (
    extract_classification_mentions,
    extract_finding_mentions,
)
from endoreg_db.services.reports.persistence import eligible_report_documents
from endoreg_db.utils.hashs import get_bytes_hash

if TYPE_CHECKING:
    from spacy.language import Language


@dataclass(frozen=True)
class ReviewContext:
    examination_id: int
    draft: PatientExaminationReportDraft
    identity: KnowledgeBaseIdentity
    context_id: str
    template_hash: str
    rules: dict[str, list[FindingTextRule]]
    choices: dict[str, list[str]]


def review_context(examination: PatientExamination) -> ReviewContext:
    draft = PatientExaminationReportDraft.model_validate(examination.report_draft)
    pin = draft.template_identity
    identity = KnowledgeBaseIdentity(
        knowledge_base_module=examination.knowledge_base_module,
        knowledge_base_version=examination.knowledge_base_version,
    )
    if (
        not draft.revision
        or not pin
        or not pin.template_hash
        or draft.module_name != identity.knowledge_base_module
        or pin.module_name != identity.knowledge_base_module
        or pin.knowledge_base_version != identity.knowledge_base_version
        or pin.lifecycle_status != "published"
    ):
        raise ValueError("Unverified reporting context")
    kb = load_module_kb(
        identity.knowledge_base_module, version=identity.knowledge_base_version
    )
    graph = build_examination_reporting_context(
        build_knowledge_base_graph_snapshot(kb, identity=identity),
        examination_name=examination.examination_safe.name,
    )
    (template,) = (
        item
        for item in graph.report_templates
        if item.name == draft.template_name
        and item.template_hash == pin.template_hash
        and item.version == pin.template_version
        and item.lifecycle_status == "published"
    )
    sections = {
        name
        for section in template.report_sections
        if isinstance(name := section.get("name"), str)
    }
    if draft.template_section_drafts.keys() - sections:
        raise ValueError("Section does not belong to the published template")
    allowed: dict[str, set[str]] = defaultdict(set)
    for section in template.report_sections:
        findings = section.get("findings", [])
        if not isinstance(findings, list):
            raise ValueError("Invalid template findings")
        for entry in findings:
            if (
                not isinstance(entry, dict)
                or entry.get("applicability_status") == "not_applicable"
            ):
                continue
            name = entry["finding"]
            classifications = entry.get("classifications", [])
            if isinstance(name, str) and isinstance(classifications, list):
                allowed[name].update(
                    row["classification"]
                    for row in classifications
                    if isinstance(row, dict)
                    and isinstance(row["classification"], str)
                    and row.get("applicability_status") != "not_applicable"
                )
    choices = {
        row.name: row.classification_choices for row in graph.concepts.classification
    }
    rules = {
        name: kb.finding[name].text_extraction
        for name in allowed
        if kb.finding[name].text_extraction
    }
    for name, definitions in rules.items():
        for rule in definitions:
            for proposal in rule.classifications:
                if (
                    proposal.classification not in allowed[name]
                    or proposal.choice not in choices[proposal.classification]
                ):
                    raise ValueError("Choice not available for this template finding")
    return ReviewContext(
        examination.pk,
        draft,
        identity,
        graph.context_id,
        pin.template_hash,
        rules,
        choices,
    )


def _digest(*parts: object) -> str:
    return get_bytes_hash(json.dumps(parts, sort_keys=True, allow_nan=False).encode())


def recommend(
    context: ReviewContext,
    text: str,
    source: Literal["section_note", "imported_report"],
    document: str,
    *,
    nlp: Language | None = None,
) -> Iterator[FindingRecommendation]:
    if not text.strip() or not context.rules:
        return
    mentions = extract_finding_mentions(text, context.rules, nlp=nlp)
    conflicting = {item.finding for item in mentions if item.presence != "present"}
    positive = [item for item in mentions if item.finding not in conflicting]
    occurrences = Counter(item.finding for item in positive)
    classification_rules = {
        name: [proposal for rule in definitions for proposal in rule.classifications]
        for name, definitions in context.rules.items()
        if occurrences[name] == 1
    }
    proposals = extract_classification_mentions(
        text, classification_rules, positive, nlp=nlp
    )
    counts = Counter((item.finding, item.classification) for item in proposals)
    source_hash = get_bytes_hash(text.encode())
    for item in positive:
        identity = FindingRecommendationIdentity(
            finding=item.finding,
            start=item.start,
            end=item.end,
            source=source,
            source_document=document,
            source_hash=source_hash,
            model_id="spacy-matcher",
            model_version=context.identity.canonical_name,
            confidence=None,
        )
        labels = [
            ClassificationRecommendation(
                classification=row.classification,
                choice=row.choice,
                start=row.start,
                end=row.end,
                evidence=text[row.start : row.end],
            )
            for row in proposals
            if row.finding == item.finding
            and counts[row.finding, row.classification] == 1
        ]
        yield FindingRecommendation(
            **identity.model_dump(),
            evidence=text[item.start : item.end],
            classifications=labels,
            id=_digest(
                context.examination_id,
                context.context_id,
                context.template_hash,
                identity.model_dump(),
                [label.model_dump(exclude={"evidence"}) for label in labels],
            ),
        )


def _candidates(
    examination: PatientExamination, context: ReviewContext, *, lock: bool
) -> Iterator[FindingRecommendation]:
    if not context.rules:
        return
    for name, section in context.draft.template_section_drafts.items():
        yield from recommend(context, section.note, "section_note", name)
    documents = eligible_report_documents(examination)
    if lock:
        documents = documents.select_for_update(of=("self", "state")).select_related(
            "state"
        )
    for report in documents:
        if report.anonymized_text:
            yield from recommend(
                context, report.anonymized_text, "imported_report", str(report.pk)
            )


def _occurrences(draft: PatientExaminationReportDraft) -> dict[str, str]:
    findings = draft.payload.get("patient_findings", [])
    if not isinstance(findings, list):
        raise ValueError("Invalid occurrences")
    result: dict[str, str] = {}
    for row in findings:
        if (
            isinstance(row, dict)
            and isinstance(row.get("local_id"), str)
            and isinstance(row.get("finding"), str)
        ):
            local_id = cast(str, row["local_id"])
            if local_id in result:
                raise ValueError("Ambiguous occurrence")
            result[local_id] = cast(str, row["finding"])
    return result


def review_findings(
    examination: PatientExamination, reviewer: User, decision: FindingReview | None
) -> dict[str, object]:
    context = review_context(examination)
    draft = context.draft
    if decision and decision.revision != draft.revision:
        raise ValueError("Stale draft")
    candidates = {
        row.id: row
        for row in _candidates(examination, context, lock=decision is not None)
    }
    occurrences = _occurrences(draft)
    previous: dict[str, FindingReview] = {}
    for payload in (
        FindingFeedback.objects.filter(
            examination=examination,
            reviewer=reviewer,
            event__decision__classification=None,
        )
        .order_by("pk")
        .values_list("event", flat=True)
    ):
        prior = FindingReviewEvent.model_validate(payload).decision
        if prior.action == "reject" or (
            prior.local_id
            and prior.suggestion_id in candidates
            and occurrences.get(prior.local_id)
            == candidates[prior.suggestion_id].finding
        ):
            previous[prior.suggestion_id] = prior
    if decision is None:
        return {
            **context.identity.model_dump(),
            "patient_examination_id": examination.pk,
            "revision": draft.revision,
            "template_name": draft.template_name,
            "candidates": [
                item.model_dump(exclude={"source_hash"})
                for key, item in candidates.items()
                if key not in previous
            ],
            "accepted": [
                {
                    "local_id": previous[key].local_id,
                    "candidate": item.model_dump(exclude={"source_hash"}),
                }
                for key, item in candidates.items()
                if key in previous and previous[key].action == "accept"
            ],
        }
    candidate = candidates[decision.suggestion_id]
    prior = previous.get(candidate.id)
    proposed_choice = None
    if decision.classification:
        if not prior or prior.local_id != decision.local_id:
            raise ValueError("Unbound classification")
        (proposal,) = (
            item
            for item in candidate.classifications
            if item.classification == decision.classification
        )
        proposed_choice = proposal.choice
        if decision.action == "accept" and decision.choice != proposed_choice:
            raise ValueError("Changed suggestion")
        if (
            decision.choice
            and decision.choice not in context.choices[decision.classification]
        ):
            raise ValueError("Invalid choice")
    elif prior and prior != decision:
        raise ValueError("Already reviewed")
    elif not prior and decision.local_id in occurrences:
        raise ValueError("Occurrence already exists")
    event = FindingReviewEvent(
        **context.identity.model_dump(),
        patient_examination_id=examination.pk,
        template_name=draft.template_name,
        template_hash=context.template_hash,
        context_id=context.context_id,
        suggestion=FindingRecommendationIdentity.model_validate(
            candidate.model_dump(exclude={"classifications", "evidence", "id"})
        ),
        decision=decision,
        proposed_choice=proposed_choice,
    ).model_dump(mode="json")
    FindingFeedback.objects.get_or_create(
        event_key=_digest(reviewer.pk, event),
        defaults={"reviewer": reviewer, "examination": examination, "event": event},
    )
    return {"recorded": True}
