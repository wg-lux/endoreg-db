"""Release migrations must preserve immutable evidence and scope re-edits."""

from pathlib import Path

import pytest
from django.contrib.auth.models import User
from lx_dtypes.models.contracts.dtypes_record_persistence import (
    DtypesRecordPersistencePayload,
)
from lx_dtypes.models.interface.KnowledgeBase import KnowledgeBase
from lx_dtypes.models.knowledge_base.examination import Examination as DtypesExamination
from lx_dtypes.packages import create_package, load_package

from endoreg_db.models.administration.person.patient.patient import Patient
from endoreg_db.models.medical.examination.examination import Examination
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.other.clinical_reference_import import ClinicalReferenceImport
from endoreg_db.models.other.study import Study
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyResolution,
)
from endoreg_db.models.other.terminology_review import TerminologyReviewEntry
from endoreg_db.services.reference_data import terminology_review as review
from endoreg_db.services.reference_data.clinical_projection import (
    import_clinical_package,
)
from endoreg_db.services.reference_data.migration_review import (
    require_terminology_review,
)
from endoreg_db.services.studies.collections import collect_study_examination

pytestmark = pytest.mark.django_db
MODULE = "review_test"
OLD, NEW = "1.0.0", "2.0.0"
SOURCE, TARGET = "inspection", "reviewed_inspection"


@pytest.fixture
def clinical(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PatientExamination:
    releases = {
        version: load_package(
            create_package(
                tmp_path / version,
                name=MODULE,
                version=version,
                records=[
                    DtypesExamination(
                        name=name, name_de="Inspektion", name_en="Inspection"
                    )
                ],
            )
        )
        for version, name in [(OLD, SOURCE), (NEW, TARGET)]
    }

    class Registry:
        def active_identity(self) -> tuple[str, str]:
            return MODULE, OLD

        def load(self, module: str, version: str) -> KnowledgeBase:
            assert module == MODULE
            return releases[version]

    monkeypatch.setattr(review, "get_terminology_service", Registry)
    import_clinical_package(releases[OLD])
    patient = Patient.objects.create(
        first_name="Synthetic",
        last_name="Review",
        patient_hash="review-test",
        is_real_person=False,
    )
    return PatientExamination.objects.create(
        patient=patient,
        examination=Examination.objects.get(name=SOURCE),
        hash="review-exam",
    )


def _resolution(
    action: str, mode: str | None = "in_place", target: str | None = None
) -> StudyVocabularyResolution:
    admin = User.objects.create_user(username="admin-review", is_superuser=True)
    return StudyVocabularyResolution.objects.create(
        global_source="terminology:" + review.terminology_digest(MODULE, NEW),
        actor=admin,
        decisions=[
            dict(group="examination", value=SOURCE, action=action, target=target)
        ],
        dataset_mode=mode,
        snapshot_digest="a" * 64,
    )


def test_activation_blocked_after_rejection(
    clinical: PatientExamination, monkeypatch: pytest.MonkeyPatch
) -> None:
    conflicts = review.terminology_conflicts(MODULE, NEW, lock=False)
    assert len(conflicts) == 1
    assert conflicts[0]["reason"] == "removed"
    assert conflicts[0]["clinical_count"] == 1
    with pytest.raises(ValueError, match="requires migration"):
        require_terminology_review(MODULE, NEW)
    _resolution("reject", None)
    with pytest.raises(ValueError, match="requires migration"):
        require_terminology_review(MODULE, NEW)
    assert not TerminologyReviewEntry.objects.exists()

    def unrelated_module(module: str, version: str) -> bool:
        return False

    monkeypatch.setattr(review, "is_terminology_upgrade", unrelated_module)
    with pytest.raises(ValueError, match="original module"):
        require_terminology_review(MODULE, NEW)


def test_clinical_reedit_is_explicit_and_scoped(clinical: PatientExamination) -> None:
    decision = _resolution("reedit")
    review.apply_terminology_decisions(MODULE, NEW, decision)
    clinical.refresh_from_db()
    assert clinical.examination_safe.name == SOURCE
    assert not review.terminology_entries(User.objects.create_user(username="other"))
    assert not review.terminology_conflicts(MODULE, NEW, lock=False)
    PatientExamination.objects.create(
        patient=clinical.patient, examination=clinical.examination, hash="additional"
    )
    arrivals = review.terminology_conflicts(MODULE, NEW, lock=False)
    assert len(arrivals) == 1 and arrivals[0]["clinical_count"] == 1
    marker = TerminologyReviewEntry.objects.get()
    with pytest.raises(ValueError, match="not part"):
        review.edit_terminology_entry(decision.actor, marker.pk, "not_a_target")
    review.edit_terminology_entry(decision.actor, marker.pk, TARGET)
    clinical.refresh_from_db()
    assert clinical.examination_safe.name == TARGET
    assert not review.terminology_entries(decision.actor)
    assert TerminologyReviewEntry.objects.get(review_of=marker).target == TARGET


def test_unlinked_per_study_mapping_fails(clinical: PatientExamination) -> None:
    with pytest.raises(ValueError, match="No study"):
        review.apply_terminology_decisions(
            MODULE, NEW, _resolution("map", "per_study", TARGET)
        )
    assert not TerminologyReviewEntry.objects.exists()


def test_per_study_mapping_preserves_pinned_evidence(
    clinical: PatientExamination,
) -> None:
    owner = User.objects.create_user(username="owner-review")
    study = Study.objects.create(name="Review", created_by=owner)
    entry = collect_study_examination(
        owner=owner,
        study=study,
        examination_scope=PatientExamination.objects.all(),
        patient_examination_id=clinical.pk,
        package_import=ClinicalReferenceImport.objects.get(module=MODULE, version=OLD),
        record=DtypesRecordPersistencePayload(
            patient=str(clinical.patient.pk),
            examination=SOURCE,
            knowledge_base_module=MODULE,
            knowledge_base_version=OLD,
        ),
    )
    decision = _resolution("map", "per_study", TARGET)
    review.apply_terminology_decisions(MODULE, NEW, decision)
    entry.refresh_from_db()
    clinical.refresh_from_db()
    assert clinical.examination_safe.name == SOURCE
    original = entry.validated_record()
    assert original.record.examination == SOURCE
    assert original.record.knowledge_base_version == OLD
    projected = review.project_terminology(entry, original)
    assert projected.record.examination == TARGET
    assert projected.record.knowledge_base_version == NEW
    assert review.affected_terminology_studies(decision) == {study.pk}


def test_global_review_updates_the_typed_ledger_and_relational_exam(
    clinical: PatientExamination,
) -> None:
    from endoreg_db.services.reference_data.migration_review import (
        global_reviews,
        resolve_global,
    )

    clinical.knowledge_base_module = MODULE
    clinical.knowledge_base_version = OLD
    clinical.dtypes_record = DtypesRecordPersistencePayload(
        patient=str(clinical.patient.pk),
        examination=SOURCE,
        knowledge_base_module=MODULE,
        knowledge_base_version=OLD,
    ).model_dump(mode="json")
    clinical.save()
    actor = User.objects.create_user(username="admin-apply", is_superuser=True)
    with pytest.raises(ValueError, match="requires migration"):
        require_terminology_review(MODULE, NEW)
    (queued,) = global_reviews(actor)
    payload = {key: queued[key] for key in ("id", "digest", "snapshot_digest")}
    assert resolve_global(
        actor,
        {
            **payload,
            "dataset_mode": "in_place",
            "decisions": [
                {
                    "group": "examination",
                    "value": SOURCE,
                    "action": "map",
                    "target": TARGET,
                }
            ],
        },
    ) == {"status": "applied"}
    clinical.refresh_from_db()
    assert clinical.examination_safe.name == TARGET
    assert clinical.dtypes_record["examination"] == TARGET
    assert clinical.knowledge_base_version == NEW
    assert not global_reviews(actor)
    require_terminology_review(MODULE, NEW)
    PatientExamination.objects.create(
        patient=clinical.patient,
        examination=Examination.objects.get(name=SOURCE),
        hash="new-after-review",
    )
    with pytest.raises(ValueError, match="requires migration"):
        require_terminology_review(MODULE, NEW)
    (updated,) = global_reviews(actor)
    assert updated["digest"] != queued["digest"]
