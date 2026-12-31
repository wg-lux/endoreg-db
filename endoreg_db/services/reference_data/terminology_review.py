"""Review typed terminology changes before the host selects a new release."""

from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby

from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from lx_dtypes.models.contracts.dtypes_record_persistence import (
    DtypesRecordPersistencePayload,
    parse_dtypes_record_persistence_payload,
)
from lx_dtypes.models.contracts.package_snapshot import (
    PackageSnapshot,
    build_package_snapshot,
)
from lx_dtypes.models.contracts.study_collection import StudyCollectionRecord
from lx_dtypes.models.knowledge_base.pydantic_main import KB_MODELS
from lx_dtypes.terminology.terminology_loader import get_terminology_service
from lx_dtypes.validation import assess_examination

from endoreg_db.models.medical.examination.examination import Examination
from endoreg_db.models.medical.finding.finding import Finding
from endoreg_db.models.medical.finding.finding_classification import (
    FindingClassification,
    FindingClassificationChoice,
)
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.medical.patient.patient_finding import PatientFinding
from endoreg_db.models.medical.patient.patient_finding_classification import (
    PatientFindingClassification,
)
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_collection_entry import StudyCollectionEntry
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyResolution,
)
from endoreg_db.models.other.terminology_review import TerminologyReviewEntry as Review
from endoreg_db.schemas.study_vocabulary_publication import review_digest
from endoreg_db.services.studies.vocabulary_clinical import examination_memberships

from .clinical_projection import (
    clinical_snapshot,
    import_clinical_references_in_transaction,
)

_FAMILIES = {
    "examination": "Examination",
    "finding": "Finding",
    "classification": "Classification",
    "classification_choice": "ClassificationChoice",
}


def _snapshot(module: str, version: str) -> PackageSnapshot:
    return build_package_snapshot(get_terminology_service().load(module, version))


def is_terminology_upgrade(module: str, version: str) -> bool:
    active = get_terminology_service().active_identity()
    return active is not None and active[0] == module and active[1] != version


def terminology_digest(module: str, version: str) -> str:
    active = get_terminology_service().active_identity()
    return review_digest(
        [
            _snapshot(*active).snapshot_id if active else None,
            _snapshot(module, version).snapshot_id,
        ]
    )


def _choice(row: KB_MODELS) -> dict[str, str]:
    return {
        "value": row.name,
        "de": row.name_de or row.name,
        "en": row.name_en or row.name,
    }


def _changed(
    old: PackageSnapshot, new: PackageSnapshot
) -> dict[tuple[str, str], tuple[KB_MODELS, str]]:
    changed: dict[tuple[str, str], tuple[KB_MODELS, str]] = {}
    transient = {"uuid", "created_at", "source_file"}
    for group, family in _FAMILIES.items():
        incoming = {item.name: item for item in new.records[family]}
        for item in old.records[family]:
            replacement = incoming.get(item.name)
            if replacement is None:
                changed[group, item.name] = (item, "removed")
            elif item.model_dump(exclude=transient) != replacement.model_dump(
                exclude=transient
            ):
                changed[group, item.name] = (item, "changed")
    return changed


def _terms(record: DtypesRecordPersistencePayload) -> set[tuple[str, str]]:
    terms: set[tuple[str, str]] = {("examination", record.examination)}
    for finding in record.patient_findings:
        terms.add(("finding", finding.finding))
        for group in finding.patient_finding_classifications:
            for choice in group.patient_finding_classification_choices:
                terms.add(("classification", choice.classification))
                terms.add(("classification_choice", choice.classification_choice))
    return terms


def _retarget(
    record: DtypesRecordPersistencePayload,
    changes: dict[tuple[str, str], str],
    package: PackageSnapshot,
) -> DtypesRecordPersistencePayload:
    if not changes.keys() <= _terms(record):
        raise ValueError("A terminology source value changed.")
    result = record.model_copy(deep=True, update=package.identity.model_dump())
    result.examination = changes.get(
        ("examination", record.examination), record.examination
    )
    for indication in result.patient_indications:
        indication.patient_examination = result.examination
    for finding in result.patient_findings:
        finding.patient_examination = result.examination
        # Nested patient_finding links identify observations, not the terminology key.
        finding.finding = changes.get(("finding", finding.finding), finding.finding)
        for group in finding.patient_finding_classifications:
            for choice in group.patient_finding_classification_choices:
                choice.classification = changes.get(
                    ("classification", choice.classification), choice.classification
                )
                choice.classification_choice = changes.get(
                    ("classification_choice", choice.classification_choice),
                    choice.classification_choice,
                )
    return parse_dtypes_record_persistence_payload(result)


def _destination(row: Review) -> PackageSnapshot:
    package = _snapshot(row.module, row.version)
    if package.snapshot_id != row.snapshot_id:
        raise ValueError("The reviewed terminology content has changed.")
    return package


def _target(row: Review) -> str | None:
    correction: Review | None = getattr(row, "correction", None)
    return correction.target if correction else row.target


def project_terminology(
    entry: StudyCollectionEntry, record: StudyCollectionRecord
) -> StudyCollectionRecord:
    """Revalidate local interpretations without altering a pinned export or assessment."""
    rows = (
        Review.objects.filter(entry=entry, review_of=None)
        .select_related("correction")
        .order_by("resolution_id", "pk")
    )
    for _, batch in groupby(rows, key=lambda row: row.resolution_id):
        pending = list(batch)
        changes = {
            (row.group, row.value): target
            for row in pending
            if (target := _target(row)) is not None
        }
        if len(changes) != len(pending):
            break
        first = pending[0]
        package = _destination(first)
        updated = _retarget(record.record, changes, package)
        evaluation = assess_examination(
            get_terminology_service().load(first.module, first.version),
            updated.model_dump(mode="python"),
            template_name=record.report_template_name,
            language=record.language,
        )
        projected = record.model_copy(
            update={
                "record": updated,
                "evaluation": evaluation,
                "package_snapshot_id": package.snapshot_id,
            }
        )
        record = StudyCollectionRecord.model_validate_json(projected.model_dump_json())
    return record


@dataclass(frozen=True)
class _Hit:
    exam: int
    pk: int
    entry: int | None = None
    ledger: bool = False
    fingerprint: str = ""


def _hits(
    source: PackageSnapshot, keys: set[tuple[str, str]], *, lock: bool
) -> dict[tuple[str, str], list[_Hit]]:
    result: dict[tuple[str, str], list[_Hit]] = defaultdict(list)
    module, version = (
        source.identity.knowledge_base_module,
        source.identity.knowledge_base_version,
    )
    entries = (
        StudyCollectionEntry.objects.select_related(
            "cohort", "study", "package_import", "patient_examination__examination"
        )
        .filter(
            Q(package_import__module=module, package_import__version=version)
            | Q(
                terminology_reviews__module=module, terminology_reviews__version=version
            )
        )
        .order_by("pk")
    )
    exams = PatientExamination.objects.filter(
        Q(knowledge_base_module=module, knowledge_base_version=version)
        | Q(knowledge_base_module="", knowledge_base_version="")
    ).order_by("pk")
    findings = PatientFinding.objects.filter(
        patient_examination__in=exams, is_active=True
    ).order_by("pk")
    classifications = PatientFindingClassification.objects.filter(
        finding__in=findings, is_active=True
    ).order_by("pk")
    if lock:
        entries = entries.select_for_update(of=("self",))
        exams = exams.select_for_update(of=("self",))
        findings = findings.select_for_update(of=("self",))
        classifications = classifications.select_for_update(of=("self",))
    seen: set[int] = set()
    for entry in entries.iterator(chunk_size=100):
        if entry.pk in seen:
            continue
        seen.add(entry.pk)
        record = project_terminology(entry, entry.validated_record())
        if record.package_snapshot_id != source.snapshot_id:
            continue
        for key in keys.intersection(_terms(record.record)):
            result[key].append(
                _Hit(
                    entry.patient_examination.pk,
                    entry.pk,
                    entry.pk,
                    fingerprint=review_digest(entry.payload),
                )
            )
    for exam in exams.select_related("examination").iterator(chunk_size=200):
        if exam.examination and (key := ("examination", exam.examination.name)) in keys:
            result[key].append(_Hit(exam.pk, exam.pk))
        if exam.dtypes_record:
            ledger = parse_dtypes_record_persistence_payload(exam.dtypes_record)
            if (ledger.knowledge_base_module, ledger.knowledge_base_version) not in {
                (module, version),
                (None, None),
            }:
                continue
            for key in keys.intersection(_terms(ledger)):
                result[key].append(
                    _Hit(
                        exam.pk,
                        exam.pk,
                        ledger=True,
                        fingerprint=review_digest(exam.dtypes_record),
                    )
                )
    for item in findings.select_related("finding").iterator(chunk_size=200):
        if (key := ("finding", item.finding.name)) in keys:
            result[key].append(_Hit(item.patient_examination_id, item.pk))
    for selection in classifications.select_related(
        "finding", "classification", "classification_choice"
    ).iterator(chunk_size=200):
        for key in (
            ("classification", selection.classification.name),
            ("classification_choice", selection.classification_choice.name),
        ):
            if key in keys:
                result[key].append(
                    _Hit(selection.finding.patient_examination_id, selection.pk)
                )
    return result


def _for_release(resolution: StudyVocabularyResolution, digest: str) -> bool:
    from .migration_review import review_package_digest

    return resolution.global_source == f"terminology:{digest}" or (
        (resolution.global_source or "").startswith("terminology:")
        and review_package_digest(resolution) == digest
    )


def _pending_hits(
    source: PackageSnapshot,
    destination: PackageSnapshot,
    keys: set[tuple[str, str]],
    *,
    lock: bool,
) -> dict[tuple[str, str], list[_Hit]]:
    """An earlier review cannot authorize an observation added after its decision."""
    hits = _hits(source, keys, lock=lock)
    previous = Review.objects.filter(
        snapshot_id=destination.snapshot_id,
        review_of=None,
    ).select_related("resolution", "correction")
    digest = review_digest([source.snapshot_id, destination.snapshot_id])
    reviewed: set[tuple[tuple[str, str], int, int, int | None, bool]] = set()
    for row in previous:
        if not _for_release(row.resolution, digest):
            continue
        if row.resolution.dataset_mode != "per_study" and _target(row) not in (
            None,
            row.value,
        ):
            # A physically remapped value has reappeared. It needs a new review.
            continue
        reviewed.add(
            (
                (row.group, row.value),
                row.examination_id,
                row.object_id,
                row.entry_id,
                row.ledger,
            )
        )
    remaining: dict[tuple[str, str], list[_Hit]] = defaultdict(list)
    for key, rows in hits.items():
        for hit in rows:
            if (key, hit.exam, hit.pk, hit.entry, hit.ledger) not in reviewed:
                remaining[key].append(hit)
    return remaining


def _targets(package: PackageSnapshot, group: str) -> list[dict[str, str]]:
    return [_choice(item) for item in package.records[_FAMILIES[group]]]


def terminology_conflicts(
    module: str, version: str, *, lock: bool
) -> list[dict[str, object]]:
    active = get_terminology_service().active_identity()
    # Switching between independent modules is not a release migration.
    if not active or active[0] != module or active[1] == version:
        return []
    old, new = _snapshot(*active), _snapshot(module, version)
    changes = _changed(old, new)
    if not changes:
        return []
    hits = _pending_hits(old, new, set(changes), lock=lock)
    memberships = examination_memberships()
    result: list[dict[str, object]] = []
    for key in sorted(hits):
        item, reason = changes[key]
        rows = hits[key]
        result.append(
            dict(
                **_choice(item),
                group=key[0],
                reason=reason,
                study_count=sum(row.entry is not None for row in rows),
                clinical_count=sum(row.entry is None for row in rows),
                cross_study_count=sum(
                    len(memberships.get(row.exam, set())) > 1 for row in rows
                ),
                targets=_targets(new, key[0]),
                can_apply=True,
                _impact=review_digest(
                    [
                        (
                            row.exam,
                            row.pk,
                            row.entry,
                            row.ledger,
                            row.fingerprint,
                            sorted(memberships.get(row.exam, set())),
                        )
                        for row in rows
                    ]
                ),
            )
        )
    return result


def affected_terminology_examinations(
    resolution: StudyVocabularyResolution,
) -> set[int]:
    return set(
        Review.objects.filter(resolution=resolution).values_list(
            "examination_id", flat=True
        )
    )


def affected_terminology_studies(resolution: StudyVocabularyResolution) -> set[int]:
    entries = Review.objects.filter(resolution=resolution, entry__isnull=False)
    direct = set(entries.values_list("entry__study_id", flat=True))
    memberships = examination_memberships()
    cohorts = {
        cohort
        for exam in affected_terminology_examinations(resolution)
        for cohort in memberships.get(exam, set())
    }
    return direct | {
        study
        for study in StudyCohort.objects.filter(pk__in=cohorts).values_list(
            "study_id", flat=True
        )
        if study is not None
    }


def potential_terminology_impact(
    keys: set[tuple[str, str]],
) -> tuple[set[int], set[int]]:
    keys = {key for key in keys if key[0] in _FAMILIES}
    if not keys:
        return set(), set()
    active = get_terminology_service().active_identity()
    if not active:
        return set(), set()
    rows = _hits(_snapshot(*active), keys, lock=False)
    exams = {hit.exam for values in rows.values() for hit in values}
    memberships = examination_memberships()
    cohorts = {cohort for exam in exams for cohort in memberships.get(exam, set())}
    studies = {
        study
        for study in StudyCohort.objects.filter(pk__in=cohorts).values_list(
            "study_id", flat=True
        )
        if study is not None
    }
    studies.update(
        StudyCollectionEntry.objects.filter(
            pk__in=[
                hit.entry
                for values in rows.values()
                for hit in values
                if hit.entry is not None
            ]
        ).values_list("study_id", flat=True)
    )
    return studies, exams


def _check_source(current: str, reviewed: str) -> None:
    if current != reviewed:
        raise ValueError("A clinical source value changed.")


def _write_clinical(row: Review, target: str) -> None:
    if target == row.value:
        return
    if row.group == "examination":
        exam = PatientExamination.objects.select_for_update().get(pk=row.object_id)
        _check_source(exam.examination_safe.name, row.value)
        new_exam = Examination.objects.get(name=target)
        if StudyCollectionEntry.objects.filter(patient_examination=exam).exists():
            raise ValueError("An immutable collection pins this examination.")
        if (
            exam.patient_findings.filter(is_active=True)
            .exclude(finding__in=new_exam.findings.all())
            .exists()
        ):
            raise ValueError("Incompatible examination findings")
        exam.examination = new_exam
        exam.save(update_fields=["examination"])
    elif row.group == "finding":
        finding = PatientFinding.objects.select_for_update().get(
            pk=row.object_id, is_active=True, patient_examination_id=row.examination_id
        )
        _check_source(finding.finding.name, row.value)
        new_finding = Finding.objects.get(name=target)
        if (
            not Examination.objects.filter(
                pk=finding.patient_examination.examination_id, findings=new_finding
            ).exists()
            or finding.classifications.filter(is_active=True)
            .exclude(classification__in=new_finding.finding_classifications.all())
            .exists()
        ):
            raise ValueError("Incompatible finding")
        finding.finding = new_finding
        finding.updated_by = row.actor
        finding.save(update_fields=["finding", "updated_by", "updated_at"])
    elif row.group in {"classification", "classification_choice"}:
        choice = PatientFindingClassification.objects.select_for_update(
            of=("self",)
        ).get(
            pk=row.object_id,
            is_active=True,
            finding__is_active=True,
            finding__patient_examination_id=row.examination_id,
        )
        if row.group == "classification":
            _check_source(choice.classification.name, row.value)
            choice.classification = FindingClassification.objects.get(
                name=target, findings=choice.finding.finding
            )
        else:
            _check_source(choice.classification_choice.name, row.value)
            replacement = FindingClassificationChoice.objects.get(name=target)
            if (
                choice.subcategories
                and replacement.subcategories
                != choice.classification_choice.subcategories
            ) or (
                choice.numerical_descriptors
                and replacement.numerical_descriptors
                != choice.classification_choice.numerical_descriptors
            ):
                raise ValueError("Incompatible choice descriptors")
            choice.classification_choice = replacement
        choice.save()
    else:
        raise ValueError("Unsupported clinical terminology group")


def _write_ledger(row: Review, package: PackageSnapshot) -> None:
    siblings = list(
        Review.objects.filter(
            resolution=row.resolution,
            ledger=True,
            object_id=row.object_id,
            review_of=None,
        ).select_related("correction")
    )
    changes = {
        (item.group, item.value): value
        for item in siblings
        if (value := _target(item)) is not None
    }
    if len(changes) != len(siblings):
        return
    exam = PatientExamination.objects.select_for_update().get(pk=row.examination_id)
    updated = _retarget(
        parse_dtypes_record_persistence_payload(exam.dtypes_record), changes, package
    )
    evaluation = assess_examination(
        get_terminology_service().load(row.module, row.version),
        updated.model_dump(mode="python"),
    )
    if not evaluation.ok:
        raise ValueError("Mapped examination failed terminology validation")
    exam.dtypes_record = updated.model_dump(mode="json")
    exam.dtypes_record_updated_at = timezone.now()
    exam.knowledge_base_module = row.module
    exam.knowledge_base_version = row.version
    exam.save(
        update_fields=[
            "dtypes_record",
            "dtypes_record_updated_at",
            "knowledge_base_module",
            "knowledge_base_version",
        ]
    )


@transaction.atomic
def apply_terminology_decisions(
    module: str, version: str, resolution: StudyVocabularyResolution
) -> None:
    if not resolution.actor.is_active or not getattr(
        resolution.actor, "is_superuser", False
    ):
        raise PermissionDenied("Global terminology requires local administration.")
    active = get_terminology_service().active_identity()
    if (
        not active
        or active[0] != module
        or active[1] == version
        or not _for_release(resolution, terminology_digest(module, version))
    ):
        raise ValueError("Stale terminology decision")
    old, new = _snapshot(*active), _snapshot(module, version)
    changes = _changed(old, new)
    hits = _pending_hits(old, new, set(changes), lock=True)
    decisions = {(d.group, d.value): d for d in resolution.validated_decisions()}
    if not hits or set(hits) != set(decisions):
        raise ValueError("Changed impact")
    ledger: dict[int, Review] = {}
    entries: dict[int, StudyCollectionEntry] = {}
    copies = resolution.dataset_mode == "per_study"
    memberships = examination_memberships() if copies else {}
    if copies and not any(
        hit.entry or memberships.get(hit.exam) for rows in hits.values() for hit in rows
    ):
        raise ValueError("No study is linked to these clinical entries.")
    if not copies and any(hit.entry is None for rows in hits.values() for hit in rows):
        # The incoming value may have no local FK yet. Use the same typed import,
        # inside the caller's reference transaction, so failures roll back together.
        import_clinical_references_in_transaction(
            clinical_snapshot(get_terminology_service().load(module, version)),
            package_snapshot=new,
        )
    for key, rows in hits.items():
        decision = decisions[key]
        if decision.action == "reject" or (
            decision.target is not None
            and decision.target
            not in {item["value"] for item in _targets(new, decision.group)}
        ):
            raise ValueError("Unavailable terminology target")
        for hit in rows:
            if copies and hit.entry is None and not memberships.get(hit.exam):
                continue
            row = Review.objects.create(
                resolution=resolution,
                actor=resolution.actor,
                entry_id=hit.entry,
                module=module,
                version=version,
                snapshot_id=new.snapshot_id,
                examination_id=hit.exam,
                object_id=hit.pk,
                ledger=hit.ledger,
                group=key[0],
                value=key[1],
                target=decision.target,
            )
            if row.entry:
                entries[row.entry.pk] = row.entry
            elif copies:
                continue
            elif row.ledger:
                ledger[hit.exam] = row
            elif decision.target:
                try:
                    _write_clinical(row, decision.target)
                except ObjectDoesNotExist as exc:
                    raise ValueError(
                        "Incompatible clinical terminology target"
                    ) from exc
    for row in ledger.values():
        _write_ledger(row, new)
    for entry in entries.values():
        project_terminology(entry, entry.validated_record())


def _visible(actor: User):
    if not actor.is_active:
        raise PermissionDenied()
    query = Review.objects.filter(review_of=None, target=None, correction=None)
    if not getattr(actor, "is_superuser", False):
        query = query.filter(entry__study__created_by=actor)
    return query


def terminology_entries(
    actor: User, cohort_id: int | None = None
) -> list[dict[str, object]]:
    rows = (
        _visible(actor)
        .select_related("entry__cohort", "entry__study", "resolution")
        .order_by("pk")
    )
    if cohort_id is not None:
        rows = rows.filter(entry__cohort_id=cohort_id)
    result: list[dict[str, object]] = []
    targets: dict[tuple[str, str], list[dict[str, str]]] = {}
    for row in rows:
        key = (row.snapshot_id, row.group)
        if key not in targets:
            targets[key] = _targets(_destination(row), row.group)
        entry = row.entry
        cohort = entry.cohort if entry else None
        result.append(
            dict(
                id=row.pk,
                entry_uuid=str(row.uuid),
                group=row.group,
                value=row.value,
                target=None,
                needs_reedit=True,
                revision=row.resolution.created_at.isoformat(),
                cohort_id=cohort.pk if cohort else None,
                cohort_name=cohort.name
                if cohort
                else entry.study.name
                if entry
                else "Klinische Akte",
                targets=targets[key],
            )
        )
    return result


@transaction.atomic
def edit_terminology_entry(actor: User, entry_id: int, target: str) -> None:
    row = _visible(actor).select_for_update(of=("self",)).get(pk=entry_id)
    destination = _destination(row)
    if target not in {item["value"] for item in _targets(destination, row.group)}:
        raise ValueError("Target is not part of this terminology")
    correction = Review.objects.create(
        review_of=row,
        actor=actor,
        resolution=row.resolution,
        entry=row.entry,
        module=row.module,
        version=row.version,
        snapshot_id=row.snapshot_id,
        examination_id=row.examination_id,
        object_id=row.object_id,
        ledger=row.ledger,
        group=row.group,
        value=row.value,
        target=target,
    )
    if row.entry:
        entry = StudyCollectionEntry.objects.select_for_update().get(pk=row.entry.pk)
        project_terminology(entry, entry.validated_record())
    elif row.resolution.dataset_mode == "per_study":
        return
    elif row.ledger:
        _write_ledger(row, destination)
    else:
        _write_clinical(correction, target)
