"""YAML-configured finding mentions; no automatic clinical confirmation."""

from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from django.db import transaction
from lx_dtypes.models.contracts.finding_extraction import (
    ClassificationMention,
    ClassificationTextRule,
    FindingExtractionEvidence,
    FindingMention,
    FindingTextRule,
)
from lx_dtypes.terminology.terminology_loader import get_terminology_service

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile

if TYPE_CHECKING:
    from spacy.language import Language


def extract_finding_mentions(
    text: str,
    findings: Mapping[str, Sequence[FindingTextRule]],
    *,
    nlp: "Language | None" = None,
) -> list[FindingMention]:
    """Match explicit token rules; longer assertions suppress contained matches.

    For example, a configured ``kein Polyp`` absent match suppresses a contained
    ``Polyp`` present match. Equal spans with differing assertions remain separate
    evidence, never silently resolved to a positive finding.
    """
    if len(text) > 1_000_000:
        raise ValueError("Report text exceeds the finding-extraction limit")
    if not any(findings.values()):
        return []
    from spacy.matcher import Matcher

    if nlp is None:
        from lx_anonymizer.ner.spacy_extractor import SpacyModelManager

        nlp = SpacyModelManager.get_model()
    matcher = Matcher(nlp.vocab, validate=True)
    rules: dict[int, tuple[str, FindingTextRule]] = {}
    for finding, definitions in findings.items():
        for definition in definitions:
            rule = FindingTextRule.model_validate(definition.model_dump())
            key = f"finding_rule_{len(rules)}"
            matcher.add(key, [rule.pattern])
            rules[nlp.vocab.strings[key]] = (finding, rule)
    # Invocation-owned document and matcher prevent state leaking across imports.
    document = nlp(text)
    mentions: list[FindingMention] = []
    for match_id, start, end in matcher(document):
        finding, rule = rules[match_id]
        span = document[start:end]
        mentions.append(
            FindingMention(
                finding=finding,
                presence=rule.presence,
                start=span.start_char,
                end=span.end_char,
            )
        )
    selected = native.select_report_finding_mentions(
        [(item.start, item.end, item.finding, item.presence) for item in mentions]
    )
    return [mentions[index] for index in selected]


def extract_classification_mentions(
    text: str,
    rules: Mapping[str, Sequence[ClassificationTextRule]],
    mentions: Sequence[FindingMention],
    *,
    nlp: "Language | None" = None,
) -> list[ClassificationMention]:
    """Attach classification matches only to a present finding in the same sentence.

    A choice mentioned elsewhere in the report never qualifies another finding,
    and absent or uncertain finding mentions never receive classifications.
    """
    if len(text) > 1_000_000:
        raise ValueError("Report text exceeds the finding-extraction limit")
    if not any(rules.values()) or not mentions:
        return []
    from spacy.matcher import Matcher

    if nlp is None:
        from lx_anonymizer.ner.spacy_extractor import SpacyModelManager

        nlp = SpacyModelManager.get_model()
    matcher = Matcher(nlp.vocab, validate=True)
    keyed: dict[int, tuple[str, ClassificationTextRule]] = {}
    for finding, definitions in rules.items():
        for definition in definitions:
            rule = ClassificationTextRule.model_validate(definition.model_dump())
            key = f"classification_rule_{len(keyed)}"
            matcher.add(key, [rule.pattern])
            keyed[nlp.vocab.strings[key]] = (finding, rule)
    document = nlp(text)
    sentences = [
        (sentence.start_char, sentence.end_char) for sentence in document.sents
    ]

    present_mentions = [
        (mention.start, mention.finding)
        for mention in mentions
        if mention.presence == "present"
    ]
    # Keep the report-span error for Python integers outside native offset bounds.
    report_end = sentences[-1][1] if sentences else 0
    if any(not 0 <= start < report_end for start, _ in present_mentions):
        raise ValueError("Mention lies outside the parsed report text")
    candidates: list[tuple[int, int, str, str, str]] = []
    for match_id, start, end in matcher(document):
        finding, rule = keyed[match_id]
        span = document[start:end]
        candidates.append(
            (span.start_char, span.end_char, finding, rule.classification, rule.choice)
        )
    selected = native.select_report_classification_mentions(
        sentences, present_mentions, candidates
    )
    return [
        ClassificationMention(
            finding=finding,
            classification=classification,
            choice=choice,
            start=start,
            end=end,
        )
        for start, end, finding, classification, choice in (
            candidates[index] for index in selected
        )
    ]


def record_report_finding_presence(report: RawPdfFile) -> None:
    """Persist source-bound evidence within the caller's publication transaction.

    An unselected registry disables this optional enrichment. Once a package is
    selected, invalid configuration fails the import instead of losing evidence.
    """
    service = get_terminology_service()
    examination = report.examination
    if examination is None and report.sensitive_meta is not None:
        examination = report.sensitive_meta.pseudo_examination
    module = examination.knowledge_base_module if examination is not None else ""
    version = examination.knowledge_base_version if examination is not None else ""
    if bool(module) != bool(version):
        raise ValueError("Finding extraction requires a complete terminology identity")
    # Absence of a registry is an explicitly unconfigured optional feature.
    # A pinned examination must still resolve, even when its registry is missing.
    if not module and not service.registry_path.exists():
        return
    identity = (module, version) if module else service.active_identity()
    if identity is None:
        return
    knowledge_base = service.load(*identity)
    rules = {
        name: finding.text_extraction
        for name, finding in knowledge_base.finding.items()
        if finding.text_extraction
    }
    if not rules:
        return
    text = report.anonymized_text
    if not isinstance(text, str) or not text.strip():
        raise ValueError(
            "Configured finding extraction requires anonymized report text"
        )
    evidence = FindingExtractionEvidence(
        knowledge_base_module=identity[0],
        knowledge_base_version=identity[1],
        mentions=extract_finding_mentions(text, rules),
    )
    with transaction.atomic():
        locked = RawPdfFile.objects.select_for_update().get(pk=report.pk)
        if locked.anonymized_text != text:
            raise ValueError("Report text changed during finding extraction")
        metadata = dict(locked.raw_meta or {})
        metadata["finding_extraction"] = evidence.model_dump(mode="json")
        locked.raw_meta = metadata
        locked.save(update_fields=["raw_meta"])
        report.raw_meta = locked.raw_meta
