"""Verify migration effects against PostgreSQL without duplicating protected records."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from lx_dtypes.models.contracts.study_setup import StudySetupDefinition

from endoreg_db.models import (
    AIDataSet,
    Center,
    LabelVideoSegment,
    Patient,
    PatientExamination,
    VideoFile,
)
from endoreg_db.models.administration.app_settings import ApplicationSettings
from endoreg_db.models.aidataset.aidataset import AIModelTrainingRun
from endoreg_db.models.hub.network_node import NetworkNode
from endoreg_db.models.other.reference_review import DatasetMigrationLink
from endoreg_db.models.other.study import Study
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyReceipt,
    StudyVocabularyResolution,
)
from endoreg_db.schemas.study_vocabulary_publication import StudyVocabularyPublication
from endoreg_db.services.studies.vocabulary import effective_vocabulary_digest
from endoreg_db.services.studies.vocabulary_datasets import (
    apply_dataset_mode,
    current_dataset_id,
    dataset_snapshot,
    dataset_preview,
)

from tests.services.test_clinical_lifecycle_facts import approved_dataset_video

pytestmark = pytest.mark.django_db


def _cohort(owner: User, study: Study, source: AIDataSet, name: str) -> StudyCohort:
    key = f"dataset_{source.pk}"
    cohort = StudyCohort.objects.create(
        name=name,
        hypothesis="Membership isolation",
        created_by=owner,
        study=study,
        definition_snapshot={
            "schema_version": "1.0",
            "definition_id": "trial",
            "definition_version": "1.0.0",
            "datasets": [{"definition_id": key, "name": source.name}],
            "cohorts": [
                {
                    "definition_id": "cohort",
                    "name": name,
                    "hypothesis": "Membership isolation",
                    "dataset_refs": [key],
                }
            ],
        },
    )
    cohort.datasets.add(source)
    return cohort


@pytest.fixture
def cohort() -> StudyCohort:
    owner = User.objects.create_user(username="migration-owner", is_staff=True)
    source = AIDataSet.objects.create(
        name="Cohort membership", owner=owner, import_identity=uuid4()
    )
    study = Study.objects.create(name="Study A", created_by=owner)
    return _cohort(owner, study, source, "Receiving cohort")


def _decision(cohort: StudyCohort, mode: str) -> StudyVocabularyResolution:
    node = NetworkNode.objects.get_or_create(
        node_key="publisher", defaults={"display_name": "Publisher"}
    )[0]
    revision = datetime.now(UTC)
    publication = StudyVocabularyPublication(
        source_node_key=node.node_key,
        cohort_uuid=cohort.definition_uuid,
        study_uuid=cohort.study.uuid if cohort.study else None,
        revision=revision.isoformat(),
        vocabulary={},
        effective_digest=effective_vocabulary_digest({}),
    )
    receipt = StudyVocabularyReceipt.objects.create(
        publisher=node,
        cohort_uuid=cohort.definition_uuid,
        revision=revision,
        digest=publication.digest,
        payload=publication.model_dump(mode="json"),
    )
    return StudyVocabularyResolution.objects.create(
        actor=cohort.created_by,
        receipt=receipt,
        cohort=cohort,
        decisions=[{"group": "gender", "value": "other", "action": "reedit"}],
        dataset_mode=mode,
        snapshot_digest=dataset_snapshot(cohort, lock=True),
    )


@pytest.mark.parametrize("mode", ["per_study", "in_place", "replace"])
def test_mode_preserves_membership_and_history(cohort: StudyCohort, mode: str) -> None:
    source = cohort.datasets.get()
    old = source.id
    actor = cohort.created_by
    assert cohort.study
    sibling = _cohort(actor, cohort.study, source, "Same study")
    other = _cohort(
        actor,
        Study.objects.create(name="Study B", created_by=actor),
        source,
        "Other study",
    )
    exam = PatientExamination.objects.create(
        patient=Patient.objects.create(patient_hash=uuid4().hex)
    )
    source.examinations.add(exam)
    video = VideoFile.objects.create(
        center=Center.objects.create(name="Video center"),
        raw_video_hash=uuid4().hex,
        fps=25.0,
        frame_count=2,
        joined_dataset=source,
    )
    segment = LabelVideoSegment.objects.create(
        video_file=video, start_frame_number=0, end_frame_number=1
    )
    source.video_annotations.add(segment)
    admitted = approved_dataset_video()
    source.videos.add(admitted)
    run = AIModelTrainingRun.objects.create(
        dataset=source,
        backbone_name="backbone",
        feature_mode="features",
        status=AIModelTrainingRun.STATUS_COMPLETED,
    )
    settings = ApplicationSettings.get_solo()
    settings.ai_dataset = source
    settings.save()
    assert dataset_preview(cohort, actor, {("gender", "other")}) == [
        {"id": old, "name": source.name}
    ]
    resolution = _decision(cohort, mode)
    assert dataset_snapshot(cohort, lock=False) == resolution.snapshot_digest
    apply_dataset_mode(resolution)
    apply_dataset_mode(resolution)
    destination = cohort.datasets.get()
    assert sibling.datasets.get() == destination
    assert destination.examinations.get() == exam
    assert destination.video_annotations.get() == segment
    assert destination.videos.get() == admitted
    assert destination.get_related_videos_queryset().get() == video
    assert (destination.id == old) == (mode == "in_place")
    retained = destination if mode == "replace" else source
    assert other.datasets.get() == retained
    assert current_dataset_id(old) == retained.pk
    assert AIDataSet.objects.filter(pk=old).exists() == (mode != "replace")
    assert AIDataSet.objects.get(import_identity=source.import_identity) == retained
    video.refresh_from_db()
    settings.refresh_from_db()
    run.refresh_from_db()
    assert video.joined_dataset == settings.ai_dataset == run.dataset == retained
    assert run.status == AIModelTrainingRun.STATUS_COMPLETED
    cohort.refresh_from_db()
    document = StudySetupDefinition.model_validate(cohort.definition_snapshot)
    assert document.cohorts[0].dataset_refs == [f"dataset_{destination.id}"]
    if mode != "in_place":
        assert document.definition_version == "1.0.1"
        link = DatasetMigrationLink.objects.get(resolution=resolution)
        assert link.source_id == old and link.destination_id == destination.pk
        assert link.study_id == (cohort.study_id if mode == "per_study" else None)


def test_preview_names_unlabelled_dataset(cohort: StudyCohort) -> None:
    source = cohort.datasets.get()
    source.name = None
    source.save(update_fields=["name"])
    assert dataset_preview(cohort, cohort.created_by, {("gender", "other")}) == [
        {"id": source.id, "name": f"Datensatz #{source.id}"}
    ]


def test_refuse_cross_owner_and_active_run(cohort: StudyCohort) -> None:
    source = cohort.datasets.get()
    resolution = _decision(cohort, "replace")
    other = User.objects.create_user(username="other-owner")
    _cohort(
        other, Study.objects.create(name="Other", created_by=other), source, "Shared"
    )
    assert dataset_snapshot(cohort, lock=True) != resolution.snapshot_digest
    assert dataset_preview(cohort, cohort.created_by, {("gender", "other")}) == []
    with pytest.raises(PermissionDenied):
        apply_dataset_mode(resolution)
    actor = cohort.created_by
    actor.is_superuser = True
    actor.save()
    AIModelTrainingRun.objects.create(
        dataset=source,
        backbone_name="backbone",
        feature_mode="features",
        status=AIModelTrainingRun.STATUS_QUEUED,
    )
    count = AIDataSet.objects.count()
    with pytest.raises(ValidationError, match="active"):
        apply_dataset_mode(resolution)
    assert AIDataSet.objects.count() == count
    assert cohort.datasets.get() == source
    assert not DatasetMigrationLink.objects.filter(resolution=resolution).exists()


def test_global_clinical_change_separates_each_study_once(cohort: StudyCohort) -> None:
    from endoreg_db.models.other.gender import Gender
    from endoreg_db.services.studies.vocabulary_clinical import apply_patient_decisions

    source = cohort.datasets.get()
    owner = cohort.created_by
    owner.is_superuser = True
    owner.save()
    other = _cohort(
        owner, Study.objects.create(name="Study B", created_by=owner), source, "Study B"
    )
    untouched = AIDataSet.objects.create(name="Unrelated", owner=owner)
    gender = Gender.objects.create(name="migration_gender")
    patient = Patient.objects.create(patient_hash=uuid4().hex, gender=gender)
    exam = PatientExamination.objects.create(patient=patient)
    source.examinations.add(exam)
    resolution = StudyVocabularyResolution.objects.create(
        global_source="catalogue:" + uuid4().hex,
        actor=owner,
        decisions=[{"group": "gender", "value": gender.name, "action": "reedit"}],
        dataset_mode="per_study",
        snapshot_digest=dataset_snapshot(None, lock=True),
    )
    assert dataset_preview(None, owner, {("gender", gender.name)}) == [
        {"id": source.id, "name": source.name}
    ]
    apply_patient_decisions(None, owner, resolution)
    apply_dataset_mode(resolution)
    assert len({source.pk, cohort.datasets.get().pk, other.datasets.get().pk}) == 3
    assert AIDataSet.objects.filter(examinations=exam).count() == 3
    assert AIDataSet.objects.filter(pk=untouched.pk).exists()
    assert set(
        DatasetMigrationLink.objects.filter(resolution=resolution).values_list(
            "study_id", flat=True
        )
    ) == {cohort.study_id, other.study_id}


def test_study_copy_preserves_joined_only_membership_after_admission(
    cohort: StudyCohort,
) -> None:
    from endoreg_db.services.clinical_lifecycle import ClinicalLifecycleTransitionError

    source = cohort.datasets.get()
    video = approved_dataset_video()
    video.joined_dataset = source
    video.save(update_fields=["joined_dataset"])
    pending = VideoFile.objects.create(
        center=video.center, raw_video_hash=uuid4().hex, joined_dataset=source
    )
    resolution = _decision(cohort, "per_study")
    with pytest.raises(ClinicalLifecycleTransitionError):
        apply_dataset_mode(resolution)
    assert cohort.datasets.get() == source
    assert not DatasetMigrationLink.objects.filter(resolution=resolution).exists()
    pending.joined_dataset = AIDataSet.objects.create(name="Pending")
    pending.save(update_fields=["joined_dataset"])
    apply_dataset_mode(_decision(cohort, "per_study"))
    video.refresh_from_db()
    assert video.joined_dataset == source
    assert cohort.datasets.get().videos.get() == video
