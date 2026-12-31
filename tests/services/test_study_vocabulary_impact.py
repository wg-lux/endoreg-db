"""Vocabulary migration interprets local snapshots without changing pinned evidence."""

from datetime import UTC

import pytest
from django.contrib.auth.models import Group, User
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from lx_dtypes.models.contracts.dtypes_record_persistence import (
    DtypesRecordPersistencePayload,
)
from rest_framework.test import APIClient

from endoreg_db.models.hub.network_node import NetworkNode
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.other.clinical_reference_import import ClinicalReferenceImport
from endoreg_db.models.other.study import Study
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.models.other.study_vocabulary_publication import (
    StudyVocabularyReceipt,
    StudyVocabularyResolution,
)
from endoreg_db.schemas.study_vocabulary_publication import StudyVocabularyPublication
from endoreg_db.services.studies.collections import collect_study_examination
from endoreg_db.services.studies.exchange import (
    capture_study_examinations,
    export_study_exchange,
)
from endoreg_db.services.studies.vocabulary import (
    effective_cohort_filters,
    effective_vocabulary_digest,
)
from endoreg_db.services.studies.vocabulary_impact import (
    affected_study_ids,
    apply_study_decisions,
    projected_record,
    study_impacts,
)

from .test_study_collections import context as context

pytestmark = pytest.mark.django_db
URL = "/api/media/studies/vocabulary/entries/"
DOC = ("document_type", "report_draft")
JOB = ("profession", "physician")


def test_interpret_and_review_without_rewriting_history(
    context: tuple[
        User,
        Study,
        PatientExamination,
        ClinicalReferenceImport,
        DtypesRecordPersistencePayload,
    ],
) -> None:
    owner, study, exam, package, record = context
    cohort = StudyCohort.objects.create(
        name="Synthetic cohort",
        hypothesis="report_draft",
        study=study,
        created_by=owner,
        filters={"document_type": DOC[1], "has_report": False},
        study_metadata={"preferred_report_profession": JOB[1]},
    )
    scope = PatientExamination.objects.all()
    entry = collect_study_examination(
        owner=owner,
        study=study,
        cohort=cohort,
        examination_scope=scope,
        cohort_examination_scope=scope,
        patient_examination_id=exam.pk,
        package_import=package,
        record=record,
    )
    historical = entry.validated_record()
    stranger = User.objects.create_user(username="other-owner")
    with pytest.raises(PermissionDenied):
        study_impacts(cohort, stranger, {DOC}, lock=False)
    impacts = study_impacts(
        cohort,
        owner,
        {DOC, JOB, ("gender", "unknown"), ("boolean", "false")},
        lock=True,
    )
    assert impacts["boolean", "false"].count == 2
    assert impacts[DOC].count == impacts[JOB].count == 2
    assert impacts["gender", "unknown"].count == 0

    peer = NetworkNode.objects.create(node_key="peer", display_name="Peer")
    now = timezone.now().astimezone(UTC)
    publication = StudyVocabularyPublication(
        source_node_key=peer.node_key,
        study_uuid=study.uuid,
        cohort_uuid=cohort.definition_uuid,
        revision=now.isoformat(),
        vocabulary={},
        effective_digest=effective_vocabulary_digest({}),
    )
    receipt = StudyVocabularyReceipt.objects.create(
        publisher=peer,
        cohort_uuid=cohort.definition_uuid,
        revision=now,
        digest=publication.digest,
        payload=publication.model_dump(mode="json"),
    )
    resolution = StudyVocabularyResolution.objects.create(
        actor=owner,
        receipt=receipt,
        cohort=cohort,
        snapshot_digest=impacts[DOC].snapshot_digest,
        dataset_mode="per_study",
        decisions=[
            {
                "group": DOC[0],
                "value": DOC[1],
                "action": "map",
                "target": "report_final",
            },
            {"group": JOB[0], "value": JOB[1], "action": "reedit"},
            {"group": "boolean", "value": "false", "action": "map", "target": "true"},
        ],
    )
    apply_study_decisions(cohort, owner, resolution)
    assert affected_study_ids(resolution) == {study.pk}
    assert effective_cohort_filters(cohort).document_type == "report_final"
    local = projected_record(entry).cohort_definition
    assert (
        local
        and local.filters.document_type == "report_final"
        and local.filters.has_report is True
        and local.hypothesis == "report_draft"
    )
    changed = study_impacts(cohort, owner, {DOC, JOB}, lock=False)
    assert changed[DOC].count == 0 and not changed[JOB].can_apply

    writers, _ = Group.objects.get_or_create(name="patient:write")
    getattr(writers, "user_set").add(owner, stranger)
    api = APIClient()
    api.force_authenticate(owner)
    for query in ("?cohort_id=a", "?cohort_id=0", "?cohort_id=1&cohort_id=2"):
        assert api.get(URL + query).status_code == 400
    rows = api.get(URL).json()["entries"]
    assert {row["kind"] for row in rows} == {"cohort", "entry"}
    assert len(api.get(URL, {"cohort_id": cohort.pk}).json()["entries"]) == 6
    for row in rows:
        body = {"id": row["id"], "target": "nurse"}
        api.force_authenticate(stranger)
        assert api.get(URL).json()["entries"] == []
        assert api.post(URL, body, format="json").status_code == 404
        api.force_authenticate(owner)
        assert (
            api.post(URL, {**body, "target": "invalid"}, format="json").status_code
            == 409
        )
        assert api.post(URL, body, format="json").status_code == 200
        assert api.post(URL, body, format="json").status_code == 409
    assert api.get(URL).json()["entries"] == []
    local = projected_record(entry).cohort_definition
    assert local and local.study_metadata.preferred_report_profession == "nurse"
    entry.refresh_from_db()
    assert entry.validated_record() == historical
    bundle = export_study_exchange(owner=owner, study=study, examination_scope=scope)
    exported = bundle.collections[0].cohort_definition
    assert exported and exported.filters.document_type == "report_draft"
    exam.dtypes_record = record.model_dump(mode="json")
    exam.save()
    captures = [
        capture_study_examinations(
            owner=owner,
            study=study,
            cohort=cohort,
            examination_scope=scope,
            cohort_examination_scope=scope,
        )[0]
        for _ in range(2)
    ]
    assert captures[0].pk == captures[1].pk != entry.pk
    fresh = captures[0].validated_record().cohort_definition
    assert fresh and fresh.filters.document_type == "report_final"
    assert fresh.study_metadata.preferred_report_profession == "nurse"
