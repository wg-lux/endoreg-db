"""Generate partial NER supervision from current clinical annotations."""

from collections import defaultdict
from typing import Literal

from django.db.models import Q, QuerySet
from lx_dtypes.models.contracts.text_embedding import ReportConceptSpan
from lx_dtypes.terminology.terminology_loader import get_terminology_service
from pydantic import BaseModel

from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.medical.finding.finding import FindingTagAssignment
from endoreg_db.models.medical.patient.patient_finding import PatientFinding
from endoreg_db.models.report.concept_embedding import ReportConceptEmbedding
from endoreg_db.services.reports.concept_embeddings import (
    anonymized_report_hash,
    validate_record_source,
)
from endoreg_db.services.reports.finding_extraction import extract_finding_mentions


class EntitySpan(BaseModel):
    start: int
    end: int
    label: str


class VocabularyTag(BaseModel):
    name: str
    source: FindingTagAssignment.Source


class FindingNerExample(BaseModel):
    text: str
    source_hash: str
    knowledge_base_module: str
    knowledge_base_version: str
    supervision: Literal["explicit_partial_spans"] = "explicit_partial_spans"
    entities: list[EntitySpan]
    finding_tags: dict[str, list[VocabularyTag]]


class FindingNerCandidate(BaseModel):
    label: str
    phrase: str
    capture: ReportConceptSpan


def _captured_spans(report: RawPdfFile) -> list[ReportConceptEmbedding]:
    records = list(
        ReportConceptEmbedding.objects.using(report._state.db)
        .filter(report=report, finding_annotation__isnull=False)
        .select_related(
            "finding_annotation__finding",
            "finding_annotation__patient_examination__patient",
        )
        .order_by("start", "end", "concept_name", "pk")
    )
    for record in records:
        record.report = report
        validate_record_source(record)
    return records


def finding_ner_example(report_scope: QuerySet[RawPdfFile]) -> FindingNerExample | None:
    """One document per report. Unmarked text has unknown annotation status."""
    report = report_scope.select_related("state", "examination__patient").get()
    digest = anonymized_report_hash(report)
    records = _captured_spans(report)
    if not records:
        return None
    keys = sorted({(r.start, r.end, r.concept_name) for r in records})
    labels = sorted({label for _, _, label in keys})
    tags: dict[str, list[VocabularyTag]] = {label: [] for label in labels}
    assignments = (
        FindingTagAssignment.objects.using(report._state.db)
        .filter(finding__name__in=labels)
        .select_related("finding", "tag")
    )
    for item in assignments:
        tags[item.finding.name].append(
            VocabularyTag(
                name=item.tag.name, source=FindingTagAssignment.Source(item.source)
            )
        )
    return FindingNerExample(
        text=report.anonymized_text,
        source_hash=digest,
        knowledge_base_module=records[0].knowledge_base_module,
        knowledge_base_version=records[0].knowledge_base_version,
        entities=[
            EntitySpan(start=start, end=end, label=label) for start, end, label in keys
        ],
        finding_tags=tags,
    )


def finding_ner_candidates(
    report_scope: QuerySet[RawPdfFile],
) -> list[FindingNerCandidate]:
    """Propose current positive rule matches only for user-attributed clinical findings."""
    report = report_scope.select_related("state", "examination__patient").get()
    digest = anonymized_report_hash(report)
    exam = report.examination
    if (
        exam is None
        or report.center_id is None
        or exam.patient.center_id != report.center_id
    ):
        raise ValueError("Report requires a same-center examination")
    findings = (
        PatientFinding.objects.using(report._state.db)
        .filter(
            Q(source=PatientFinding.Source.MANUAL)
            | Q(source=PatientFinding.Source.REPORT_TEXT, source_report=report),
            patient_examination=exam,
            is_active=True,
            created_by__isnull=False,
        )
        .select_related("finding")
        .order_by("pk")
    )
    targets: defaultdict[str, list[int]] = defaultdict(list)
    for finding in findings:
        targets[finding.finding.name].append(finding.pk)
    if not targets:
        return []
    if not exam.knowledge_base_module or not exam.knowledge_base_version:
        raise ValueError("Review candidates require pinned examination terminology")
    kb = get_terminology_service().load(
        exam.knowledge_base_module, exam.knowledge_base_version
    )
    if targets.keys() - kb.finding.keys():
        raise ValueError("A documented finding is missing from the pinned terminology")
    rules = {name: kb.finding[name].text_extraction for name in targets}
    text = report.anonymized_text
    mentions = extract_finding_mentions(text, rules)
    captured = {
        (r.start, r.end, r.finding_annotation_id) for r in _captured_spans(report)
    }
    assertions: defaultdict[tuple[int, int, str], set[str]] = defaultdict(set)
    for mention in mentions:
        assertions[mention.start, mention.end, mention.finding].add(mention.presence)
    return [
        FindingNerCandidate(
            label=name,
            phrase=text[start:end],
            capture=ReportConceptSpan(
                report_id=report.pk,
                source_hash=digest,
                start=start,
                end=end,
                concept_kind="finding",
                annotation_id=target,
            ),
        )
        for (start, end, name), presence in sorted(assertions.items())
        if presence == {"present"}
        for target in targets[name]
        if (start, end, target) not in captured
    ]
