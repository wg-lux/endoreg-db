"""Clinical fields covered by a local study vocabulary decision.

Only explicit memberships count. A patient may occur in multiple examinations.
Never infer membership by rerunning the cohort's mutable discovery filters.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from django.contrib.auth.models import User
from django.db import transaction
from django.db.models import Q
from lx_dtypes.models.contracts.study_metadata import StudyMetadata

from endoreg_db.models.administration.person.patient.patient import Patient
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.pdf.report_file import (
    AnonymExaminationReport,
    AnonymHistologyReport,
)
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_collection_entry import StudyCollectionEntry
from endoreg_db.models.other.study_vocabulary_clinical import (
    StudyVocabularyClinicalChange as Change,
)
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyResolution,
)
from endoreg_db.schemas.persisted_json import validate_raw_pdf_meta_payload
from endoreg_db.schemas.study_vocabulary_publication import (
    VocabularyImpact,
    review_digest,
)
from endoreg_db.services.centers.access import resolve_allowed_center_ids
from endoreg_db.services.patient_identity.verification import (
    sensitive_meta_verification_guard,
)
from endoreg_db.services.reports.materialization import (
    DOCUMENT_TYPE_VALUES,
    ensure_document_types,
)
from endoreg_db.services.studies.vocabulary import (
    cohort_metadata,
    host_study_vocabulary,
    selectable_genders,
)


def examination_memberships() -> dict[int, set[int]]:
    memberships: dict[int, set[int]] = defaultdict(set)
    for relation in (
        "imported_examinations__pk",
        "collection_entries__patient_examination_id",
        "datasets__examinations__pk",
    ):
        for cohort_id, exam_id in StudyCohort.objects.values_list("pk", relation):
            if exam_id is not None:
                memberships[exam_id].add(cohort_id)
    return dict(memberships)


@dataclass(frozen=True)
class _Record:
    kind: str
    object_id: int
    center_id: int | None
    key: tuple[str, str]
    exams: tuple[int, ...]
    cohorts: tuple[int, ...]
    standalone_studies: tuple[int, ...]
    source: str
    pending: bool
    linked_report: int | None = None

    def shared(self, cohort: StudyCohort | None) -> bool:
        return (
            len(self.cohorts) + len(self.standalone_studies) > 1
            if cohort is None
            else any(i != cohort.pk for i in self.cohorts)
            or any(s != cohort.study_id for s in self.standalone_studies)
        )


def _records(
    cohort: StudyCohort | None,
    keys: set[tuple[str, str]],
    *,
    lock: bool,
    review: Change | None = None,
) -> list[_Record]:
    genders = {v for g, v in keys if g == "gender"}
    types = {v for g, v in keys if g == "document_type"}
    if not (genders or types):
        return []
    memberships = examination_memberships()
    standalone: dict[int, set[int]] = defaultdict(set)
    for exam, study in StudyCollectionEntry.objects.filter(
        cohort__isnull=True
    ).values_list("patient_examination_id", "study_id"):
        standalone[exam].add(study)
    # Apply successive decisions to the current study value, preserving the
    # physical value in the digest and refusing conflicting shared writes.
    projections: dict[tuple[str, int], str] = {}
    if cohort:
        for change in Change.objects.filter(
            cohort=cohort, resolution__dataset_mode="per_study"
        ).order_by("pk"):
            projections[change.kind, change.object_id] = change.target or change.value
    pending = set(
        Change.objects.filter(action="reedit", correction__isnull=True).values_list(
            "kind", "object_id"
        )
    )

    def projected(kind: str) -> Q:
        return Q(pk__in=[pk for (source, pk) in projections if source == kind])

    def subject(kind: str) -> Q:
        # A single correction locks only its subject and any paired document.
        if review is None:
            return Q()
        if review.kind == kind:
            return Q(pk=review.object_id)
        if kind == "report" and review.kind == "pdf":
            return Q(raw_pdf_file__pk=review.object_id)
        if kind == "pdf" and review.kind == "report":
            return Q(anonym_examination_report_id=review.object_id)
        return Q(pk__in=[])

    patient_exams: dict[int, set[int]] = defaultdict(set)
    linked: list[int] = []
    exams = PatientExamination.objects.all()
    if cohort:
        linked = [i for i, c in memberships.items() if cohort.pk in c]
        exams = exams.filter(
            patient_id__in=exams.filter(pk__in=linked).values("patient_id")
        )
    for exam, patient in exams.values_list("pk", "patient_id"):
        if patient is not None:
            patient_exams[patient].add(exam)
    records: list[_Record] = []

    def add(
        kind: str,
        pk: int,
        center: int | None,
        value: str,
        patient: int | None,
        exam: int | None = None,
        report: int | None = None,
    ) -> None:
        ids: set[int] = (
            {exam}
            if exam is not None
            else patient_exams.get(patient, set())
            if patient is not None
            else set()
        )
        groups = {c for i in ids for c in memberships.get(i, ())}
        if cohort and cohort.pk not in groups:
            return
        group = "gender" if kind in {"patient", "sensitive_meta"} else "document_type"
        key = (group, projections.get((kind, pk), value))
        if key not in keys:
            return
        records.append(
            _Record(
                kind,
                pk,
                center,
                key,
                tuple(sorted(ids)),
                tuple(sorted(groups)),
                tuple(sorted({study for i in ids for study in standalone.get(i, ())})),
                value,
                (kind, pk) in pending,
                report,
            )
        )

    if genders:
        patients = Patient.objects.filter(
            subject("patient"), Q(gender__name__in=genders) | projected("patient")
        ).order_by("pk")
        sensitive = SensitiveMeta.objects.filter(
            subject("sensitive_meta"),
            Q(patient_gender__name__in=genders) | projected("sensitive_meta"),
        ).order_by("pk")
        if cohort:
            patients = patients.filter(pk__in=patient_exams)
            sensitive = sensitive.filter(
                Q(pseudo_patient_id__in=patient_exams)
                | Q(pseudo_examination_id__in=linked)
            )
        if lock:
            patients = patients.select_for_update(of=("self",))
            sensitive = sensitive.select_for_update(of=("self",))
        for pk, center, value in patients.values_list(
            "pk", "center_id", "gender__name"
        ):
            add("patient", pk, center, value, pk)
        for pk, center, value, patient, exam in sensitive.values_list(
            "pk",
            "center_id",
            "patient_gender__name",
            "pseudo_patient_id",
            "pseudo_examination_id",
        ):
            add("sensitive_meta", pk, center, value, patient, exam)
    if types:
        pdfs = RawPdfFile.objects.filter(
            subject("pdf"), Q(raw_meta__document_type__in=types) | projected("pdf")
        ).order_by("pk")
        if cohort:
            pdfs = pdfs.filter(
                Q(examination_id__in=linked)
                | Q(anonym_examination_report__patient_examination_id__in=linked)
                | Q(sensitive_meta__pseudo_examination_id__in=linked)
                | Q(patient_id__in=patient_exams)
            )
        if lock:
            pdfs = pdfs.select_for_update(of=("self",))
        for (
            pk,
            center,
            value,
            patient,
            exam,
            report,
            report_exam,
            meta_exam,
        ) in pdfs.values_list(
            "pk",
            "center_id",
            "raw_meta__document_type",
            "patient_id",
            "examination_id",
            "anonym_examination_report_id",
            "anonym_examination_report__patient_examination_id",
            "sensitive_meta__pseudo_examination_id",
        ):
            add(
                "pdf",
                pk,
                center,
                value,
                patient,
                exam or report_exam or meta_exam,
                report,
            )
        for kind, model in (
            ("report", AnonymExaminationReport),
            ("histology", AnonymHistologyReport),
        ):
            reports = model.objects.filter(
                subject(kind),
                Q(type__name__in=types)
                | Q(type__isnull=True, meta__document_type__in=types)
                | projected(kind),
            ).order_by("pk")
            if cohort:
                reports = reports.filter(
                    Q(patient_examination_id__in=linked)
                    | Q(sensitive_meta__pseudo_examination_id__in=linked)
                    | Q(patient_id__in=patient_exams)
                )
            if lock:
                reports = reports.select_for_update(of=("self",))
            for (
                pk,
                center,
                value,
                fallback,
                patient,
                exam,
                meta_exam,
            ) in reports.values_list(
                "pk",
                "center_id",
                "type__name",
                "meta__document_type",
                "patient_id",
                "patient_examination_id",
                "sensitive_meta__pseudo_examination_id",
            ):
                add(
                    kind,
                    pk,
                    center,
                    value or fallback,
                    patient,
                    exam or meta_exam,
                    pk if kind == "report" else None,
                )
    return records


def _allowed(actor: User, cohort: StudyCohort | None, records: list[_Record]) -> bool:
    if not actor.is_active:
        return False
    if bool(getattr(actor, "is_superuser", False)):
        return True
    if not cohort or cohort.created_by_id != actor.pk:
        return False
    centers = resolve_allowed_center_ids(actor)
    return all(
        not record.shared(cohort) and (centers is None or record.center_id in centers)
        for record in records
    )


def patient_impacts(
    cohort: StudyCohort | None, actor: User, keys: set[tuple[str, str]], *, lock: bool
) -> dict[tuple[str, str], VocabularyImpact]:
    by_key: dict[tuple[str, str], list[_Record]] = defaultdict(list)
    for record in _records(cohort, keys, lock=lock):
        by_key[record.key].append(record)
    return {
        key: VocabularyImpact(
            count=len(rows),
            cross_study_count=sum(row.shared(cohort) for row in rows),
            can_apply=_allowed(actor, cohort, rows)
            and not any(r.pending for r in rows),
            snapshot_digest=review_digest([vars(r) for r in rows]),
        )
        for key, rows in ((k, by_key[k]) for k in keys)
    }


def _targets(
    resolution: StudyVocabularyResolution,
    group: str,
    *,
    current: StudyCohort | None = None,
) -> dict[str, str]:
    vocabulary = host_study_vocabulary(
        cohort_metadata(current).vocabulary
        if current
        else StudyMetadata.model_validate(
            {"vocabulary": resolution.effective_vocabulary}
        ).vocabulary
    )
    available = (
        set(selectable_genders(vocabulary).values_list("name", flat=True))
        if group == "gender"
        else set(DOCUMENT_TYPE_VALUES)
    )
    return {
        o.value: o.de
        for o in vocabulary.groups[group]
        if o.selectable and o.value in available
    }


def review_targets(change: Change) -> dict[str, str]:
    return _targets(change.resolution, change.group, current=change.cohort)


def _write(record: _Record, target: str) -> None:
    pk = record.object_id
    if record.key[0] == "gender":
        from endoreg_db.models.other.gender import Gender

        gender = Gender.objects.get(name=target)
        if record.kind == "patient":
            Patient.objects.filter(pk=pk).update(gender=gender)
        else:
            # Remap only the FK. Running identity extraction would relink the patient.
            meta = SensitiveMeta.objects.get(pk=pk)
            with sensitive_meta_verification_guard(meta):
                SensitiveMeta.objects.filter(pk=pk).update(patient_gender=gender)
    elif record.kind == "pdf":
        pdf = RawPdfFile.objects.get(pk=pk)
        pdf.raw_meta = {**(pdf.raw_meta or {}), "document_type": target}
        pdf.clean()
        raw_meta = validate_raw_pdf_meta_payload(pdf.raw_meta)
        # Metadata-only update must not restage or open encrypted media.
        RawPdfFile.objects.filter(pk=pk).update(raw_meta=raw_meta)
    else:
        model = (
            AnonymExaminationReport
            if record.kind == "report"
            else AnonymHistologyReport
        )
        report = model.objects.get(pk=pk)
        metadata: dict[str, object] = report.meta or {}
        if metadata.get("document_type", record.key[1]) != record.key[1]:
            raise ValueError("Inconsistent report type")
        report.type = ensure_document_types()[target]
        report.meta = {**(report.meta or {}), "document_type": target}
        report.save(update_fields=["type", "meta"])


@transaction.atomic
def apply_patient_decisions(
    cohort: StudyCohort | None, actor: User, resolution: StudyVocabularyResolution
) -> None:
    if (
        resolution.cohort_id != (cohort.pk if cohort else None)
        or resolution.actor_id != actor.pk
    ):
        raise PermissionError("Mismatched clinical review")
    decisions = {
        (d.group, d.value): d
        for d in resolution.validated_decisions()
        if d.action != "reject"
    }
    records = _records(cohort, set(decisions), lock=True)
    if not _allowed(actor, cohort, records):
        raise PermissionError("Clinical review requires broader access")
    overlay = resolution.dataset_mode == "per_study"
    if any(
        row.pending or (not overlay and row.source != row.key[1]) for row in records
    ):
        raise ValueError(
            "Resolve the pending review or use the existing study projection"
        )
    if records and overlay and not any(r.cohorts for r in records):
        raise ValueError("No explicitly linked study for these records")
    targets = {
        group: _targets(resolution, group) for group in {r.key[0] for r in records}
    }
    for row in records:
        decision = decisions[row.key]
        if decision.target and decision.target not in targets[decision.group]:
            raise ValueError("Unavailable clinical vocabulary target")
        scopes = row.cohorts if overlay and cohort is None else (resolution.cohort_id,)
        for scope in scopes:
            Change.objects.create(
                resolution=resolution,
                actor=actor,
                cohort_id=scope,
                kind=row.kind,
                object_id=row.object_id,
                center_id=row.center_id,
                group=decision.group,
                value=decision.value,
                action=decision.action,
                target=decision.target,
            )
        if decision.target and not overlay:
            _write(row, decision.target)


def potential_examination_ids(keys: set[tuple[str, str]]) -> set[int]:
    return {i for row in _records(None, keys, lock=False) for i in row.exams}


def affected_examination_ids(resolution: StudyVocabularyResolution) -> set[int]:
    changes = Change.objects.filter(resolution=resolution)
    keys = {
        (
            c.group,
            c.value
            if resolution.dataset_mode == "per_study" and not resolution.cohort_id
            else c.target or c.value,
        )
        for c in changes
    }
    ids = {(c.kind, c.object_id) for c in changes}
    return {
        i
        for row in _records(resolution.cohort, keys, lock=False)
        if (row.kind, row.object_id) in ids
        for i in row.exams
    }


def study_patient_genders(cohort_id: int) -> dict[int, str | None]:
    """Study-only values in chronological order. None marks a pending review."""
    return dict(
        Change.objects.filter(
            cohort_id=cohort_id, kind="patient", resolution__dataset_mode="per_study"
        )
        .order_by("pk")
        .values_list("object_id", "target")
    )


def _pending(cohort_id: int | None, actor: User):
    changes = Change.objects.filter(action="reedit", correction__isnull=True)
    if cohort_id is not None:
        changes = changes.filter(cohort_id=cohort_id)
    if not actor.is_active:
        return changes.none()
    if not bool(getattr(actor, "is_superuser", False)):
        changes = changes.filter(cohort__created_by=actor)
        centers = resolve_allowed_center_ids(actor)
        if centers is not None:
            changes = changes.filter(center_id__in=centers)
    return changes


def clinical_reedits(cohort_id: int | None, actor: User) -> list[dict[str, object]]:
    changes = (
        _pending(cohort_id, actor).select_related("resolution", "cohort").order_by("pk")
    )
    targets: dict[tuple[int, str], dict[str, str]] = {}
    keys: dict[StudyCohort | None, set[tuple[str, str]]] = defaultdict(set)
    for c in changes:
        keys[c.cohort].add((c.group, c.value))
    records = {
        (scope, r.kind, r.object_id): r
        for scope, values in keys.items()
        for r in _records(scope, values, lock=False)
    }
    rows: list[dict[str, object]] = []
    for c in changes:
        record = records.get((c.cohort, c.kind, c.object_id))
        if (
            not record
            or record.key != (c.group, c.value)
            or record.center_id != c.center_id
            or (c.cohort_id and c.cohort_id not in record.cohorts)
        ):
            continue
        scope = (c.cohort_id or 0, c.group)
        if scope not in targets:
            targets[scope] = review_targets(c)
        rows.append(
            dict(
                id=c.pk,
                cohort_id=c.cohort_id,
                cohort_name=c.cohort.name if c.cohort else "",
                kind=c.kind,
                object_id=c.object_id,
                group=c.group,
                value=c.value,
                targets=[
                    dict(value=value, label=label)
                    for value, label in targets[scope].items()
                ],
                can_apply=_allowed(actor, c.cohort, [record]),
            )
        )
    return rows


@transaction.atomic
def correct_clinical_record(actor: User, change_id: int, target: str) -> None:
    change = (
        _pending(None, actor)
        .select_for_update(of=("self",))
        .filter(pk=change_id)
        .first()
    )
    if not change:
        raise PermissionError("Clinical review unavailable")
    if target not in review_targets(change):
        raise ValueError("Unavailable clinical vocabulary target")
    records = _records(
        change.cohort, {(change.group, change.value)}, lock=True, review=change
    )
    row = next(
        (
            r
            for r in records
            if r.kind == change.kind
            and r.object_id == change.object_id
            and r.center_id == change.center_id
        ),
        None,
    )
    if not row:
        raise ValueError("Clinical record changed")
    related = [
        r
        for r in records
        if r == row or (row.linked_report and row.linked_report == r.linked_report)
    ]
    if not _allowed(actor, change.cohort, related):
        raise PermissionError("Clinical review requires broader access")
    for record in related:
        original = (
            _pending(change.cohort_id, actor)
            .filter(
                resolution=change.resolution,
                kind=record.kind,
                object_id=record.object_id,
                center_id=record.center_id,
            )
            .first()
        )
        if not original:
            raise ValueError("Linked clinical record changed")
        Change.objects.create(
            resolution=change.resolution,
            actor=actor,
            cohort=change.cohort,
            kind=record.kind,
            object_id=record.object_id,
            center_id=record.center_id,
            group=change.group,
            value=change.value,
            action="map",
            target=target,
            review_of=original,
        )
        if change.resolution.dataset_mode != "per_study":
            _write(record, target)
