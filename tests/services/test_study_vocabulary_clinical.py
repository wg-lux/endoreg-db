"""Explicit scope, atomic migration, and patient data isolation."""

from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

from endoreg_db.models.administration.person.patient.patient import Patient
from endoreg_db.models.aidataset.aidataset import AIDataSet
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.pdf.report_file import (
    AnonymExaminationReport,
    AnonymHistologyReport,
)
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
from endoreg_db.models.other.gender import Gender
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_vocabulary_clinical import (
    StudyVocabularyClinicalChange as Change,
)
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyResolution,
)
from endoreg_db.models.state.raw_pdf import RawPdfState
from endoreg_db.serializers.patient.patient import PatientSerializer
from endoreg_db.services.reports.materialization import ensure_document_types
from endoreg_db.services.studies.cohort import (
    StudyCohortFilters,
    query_study_cohort_examinations,
)
from endoreg_db.services.studies.vocabulary_clinical import (
    affected_examination_ids,
    apply_patient_decisions,
    clinical_reedits,
    correct_clinical_record,
    patient_impacts,
    potential_examination_ids,
    study_patient_genders,
)
from endoreg_db.views.media.study_vocabulary_clinical import StudyVocabularyClinicalView
from tests.helpers.media_states import create_media_state

pytestmark = pytest.mark.django_db


@pytest.fixture
def admin() -> User:
    return User.objects.create_user(username="reviewer", is_superuser=True)


@pytest.fixture
def exam() -> PatientExamination:
    legacy = Gender.objects.create(name="legacy")
    Gender.objects.create(name="female")
    patient = Patient.objects.create(
        first_name="Synthetic",
        last_name="Patient",
        patient_hash="example",
        gender=legacy,
        is_real_person=False,
    )
    return PatientExamination.objects.create(patient=patient, hash="synthetic")


def _resolution(
    admin: User,
    mode: str,
    action: str = "map",
    *,
    group: str = "gender",
    value: str = "legacy",
    target: str = "female",
) -> StudyVocabularyResolution:
    return StudyVocabularyResolution.objects.create(
        actor=admin,
        global_source=str(uuid4()),
        snapshot_digest="0" * 64,
        dataset_mode=mode,
        decisions=[
            dict(
                group=group,
                value=value,
                action=action,
                target=target if action == "map" else None,
            )
        ],
    )


def _cohort(user: User, name: str) -> StudyCohort:
    return StudyCohort.objects.create(
        created_by=user, name=name, hypothesis="Synthetic"
    )


def test_cross_study_memberships_exclude_live_candidates(
    admin: User, exam: PatientExamination
) -> None:
    owner = User.objects.create_user(username="owner", is_staff=True)
    first, second = _cohort(owner, "One"), _cohort(admin, "Two")
    key = ("gender", "legacy")
    assert patient_impacts(first, owner, {key}, lock=False)[key].count == 0
    first.imported_examinations.add(exam)
    old = patient_impacts(first, owner, {key}, lock=False)[key]
    assert old.count == 1 and old.can_apply
    dataset = AIDataSet.objects.create(name="linked", dataset_type="clinical")
    dataset.examinations.add(exam)
    second.datasets.add(dataset)
    new = patient_impacts(first, owner, {key}, lock=True)[key]
    assert new.cross_study_count == 1 and not new.can_apply
    assert old.snapshot_digest != new.snapshot_digest
    assert potential_examination_ids({key}) == {exam.pk}
    resolution = _resolution(admin, "per_study")
    apply_patient_decisions(None, admin, resolution)
    assert affected_examination_ids(resolution) == {exam.pk}
    projected_key = ("gender", "female")
    current = patient_impacts(second, admin, {key, projected_key}, lock=False)
    assert current[projected_key].count == 1 and current[key].count == 0
    assert (
        study_patient_genders(first.pk)
        == study_patient_genders(second.pk)
        == {exam.patient.pk: "female"}
    )
    exam.patient.refresh_from_db()
    assert exam.patient.gender == Gender.objects.get(name="legacy")
    request = APIRequestFactory().get("/", {"cohort_id": second.pk})
    force_authenticate(request, user=admin)
    context = {"request": StudyVocabularyClinicalView().initialize_request(request)}
    assert (
        PatientSerializer(context=context).to_representation(exam.patient)["gender"]
        == "female"
    )
    assert PatientSerializer().to_representation(exam.patient)["gender"] == "legacy"
    serializer = PatientSerializer(
        exam.patient, data={"gender": "female"}, context=context, partial=True
    )
    assert serializer.is_valid(raise_exception=True)
    assert "gender" not in serializer.validated_data


def test_unlinked_per_study_fails_closed(admin: User, exam: PatientExamination) -> None:
    with pytest.raises(ValueError, match="No explicitly linked"):
        apply_patient_decisions(None, admin, _resolution(admin, "per_study"))
    assert not Change.objects.exists()


@pytest.mark.parametrize("mode", ["replace", "in_place"])
def test_mapping_preserves_identity_and_immutable_audit(
    admin: User, exam: PatientExamination, mode: str
) -> None:
    meta = SensitiveMeta.objects.bulk_create(
        [
            SensitiveMeta(
                pseudo_patient=exam.patient,
                pseudo_examination=exam,
                patient_gender=exam.patient.gender,
                patient_hash="existing",
            )
        ]
    )[0]
    resolution = _resolution(admin, mode)
    apply_patient_decisions(None, admin, resolution)
    exam.patient.refresh_from_db()
    meta.refresh_from_db()
    assert (
        meta.patient_gender == exam.patient.gender == Gender.objects.get(name="female")
    )
    assert meta.patient_hash == "existing" and meta.pseudo_examination_id == exam.pk
    assert affected_examination_ids(resolution) == {exam.pk}
    assert Change.objects.filter(value="legacy", target="female").count() == 2
    with pytest.raises(ValidationError):
        Change.objects.get(kind="patient").save()


def test_review_targets_and_authorization(
    admin: User, exam: PatientExamination
) -> None:
    apply_patient_decisions(None, admin, _resolution(admin, "in_place", "reedit"))
    marker = Change.objects.get()
    key = ("gender", "legacy")
    assert not patient_impacts(None, admin, {key}, lock=False)[key].can_apply
    with pytest.raises(ValueError, match="pending review"):
        apply_patient_decisions(None, admin, _resolution(admin, "replace"))
    viewer = User.objects.create_user(username="other", is_staff=True)
    assert not clinical_reedits(None, viewer)
    with pytest.raises(PermissionError):
        correct_clinical_record(viewer, marker.pk, "female")
    with pytest.raises(ValueError):
        correct_clinical_record(admin, marker.pk, "bad")
    assert clinical_reedits(None, admin)[0]["object_id"] == exam.patient.pk
    malformed = APIRequestFactory().get("/?cohort_id=1&cohort_id=2")
    force_authenticate(malformed, user=admin)
    assert StudyVocabularyClinicalView.as_view()(malformed).status_code == 400
    queue = APIRequestFactory().get("/")
    force_authenticate(queue, user=admin)
    assert StudyVocabularyClinicalView.as_view()(queue).status_code == 200
    request = APIRequestFactory().post(
        "/", {"id": marker.pk, "target": "female"}, format="json"
    )
    force_authenticate(request, user=admin)
    assert StudyVocabularyClinicalView.as_view()(request).status_code == 200
    assert not clinical_reedits(None, admin)
    assert Change.objects.get(review_of=marker).target == "female"
    with pytest.raises(PermissionError):
        correct_clinical_record(admin, marker.pk, "female")


def test_stale_review_refuses_to_overwrite_a_new_value(
    admin: User, exam: PatientExamination
) -> None:
    apply_patient_decisions(None, admin, _resolution(admin, "in_place", "reedit"))
    Patient.objects.filter(pk=exam.patient.pk).update(gender=None)
    with pytest.raises(ValueError):
        correct_clinical_record(admin, Change.objects.get().pk, "female")
    assert Change.objects.count() == 1


def test_pdf_and_report_correction_are_atomic(
    admin: User, exam: PatientExamination
) -> None:
    old = ensure_document_types()["report_draft"]
    report = AnonymExaminationReport.objects.create(
        type=old,
        patient_examination=exam,
        meta={"document_type": old.name},
        text="preserve",
    )
    histology = AnonymHistologyReport.objects.create(type=old, patient_examination=exam)
    pdf = RawPdfFile.objects.bulk_create(
        [
            RawPdfFile(
                pdf_hash="synthetic",
                examination=exam,
                anonym_examination_report=report,
                raw_meta={"document_type": old.name},
            )
        ]
    )[0]
    resolution = _resolution(
        admin, "in_place", "reedit", group="document_type", value=old.name
    )
    apply_patient_decisions(None, admin, resolution)
    assert Change.objects.count() == 3
    correct_clinical_record(admin, Change.objects.get(kind="pdf").pk, "report_final")
    report.refresh_from_db()
    pdf.refresh_from_db()
    histology.refresh_from_db()
    assert report.type.name == "report_final" and report.text == "preserve"
    assert report.meta == pdf.raw_meta == {"document_type": "report_final"}
    assert histology.type == old
    assert len(clinical_reedits(None, admin)) == 1


def test_study_filter_uses_overlay_without_changing_shared_pdf(
    admin: User, exam: PatientExamination
) -> None:
    cohort = _cohort(admin, "Reports")
    cohort.imported_examinations.add(exam)
    state = create_media_state(
        RawPdfState, anonymization_validated=True, processed_file_sha256="1" * 64
    )
    RawPdfFile.objects.bulk_create(
        [
            RawPdfFile(
                pdf_hash="synthetic",
                examination=exam,
                state=state,
                processed_file="synthetic.pdf",
                raw_meta={"document_type": "report_draft"},
            )
        ]
    )
    resolution = _resolution(
        admin,
        "per_study",
        group="document_type",
        value="report_draft",
        target="report_final",
    )
    apply_patient_decisions(None, admin, resolution)
    old = StudyCohortFilters(document_type="report_draft")
    new = StudyCohortFilters(document_type="report_final")
    assert query_study_cohort_examinations(old).get() == exam
    assert not query_study_cohort_examinations(old, cohort_id=cohort.pk).exists()
    assert query_study_cohort_examinations(new, cohort_id=cohort.pk).get() == exam
