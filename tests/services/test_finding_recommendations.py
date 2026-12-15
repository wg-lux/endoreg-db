from collections.abc import Iterator
from pathlib import Path

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import override_settings
from lx_dtypes.models.contracts.finding_extraction import FindingReview
from lx_dtypes.models.contracts.knowledge_base import KnowledgeBaseIdentity
from lx_dtypes.models.contracts.knowledge_base_graph import (
    build_knowledge_base_graph_snapshot,
)
from lx_dtypes.terminology.terminology_loader import get_terminology_service
from rest_framework.test import APIClient

from endoreg_db.models.administration.person.patient.patient import Patient
from endoreg_db.models.medical.examination.examination import Examination
from endoreg_db.models.medical.patient.patient_examination import PatientExamination
from endoreg_db.models.report.finding_feedback import FindingFeedback
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from tests.services import test_clinical_lifecycle_facts as lifecycle
from endoreg_db.utils.file_operations import atomic_write_file, ensure_directory


source_documents = lifecycle.annotation_documents


@pytest.fixture
def saved_exam(tmp_path: Path) -> Iterator[PatientExamination]:
    module = ensure_directory(tmp_path / "recommendations")
    for name, content in {
        "config.yaml": "name: recommendations\nversion: 1.0.0\ndata:\n  files: [review.yml]\n",
        "review.yml": """
- model: examination
  name: colonoscopy
  findings: [polyp]
- model: classification_choice
  name: small
- model: classification_choice
  name: large
- model: classification
  name: size
  classification_choices: [small, large]
- model: finding
  name: polyp
  classifications: [size]
  text_extraction:
    - presence: present
      pattern: [{LOWER: polyp}]
      classifications:
        - classification: size
          choice: small
          pattern: [{LOWER: klein}]
    - presence: absent
      pattern: [{LOWER: kein}, {LOWER: polyp}]
    - presence: uncertain
      pattern: [{LOWER: fraglich}, {LOWER: polyp}]
- model: report_template_section
  name: findings
  findings:
    - finding: polyp
      classifications: [{classification: size}]
- model: report_template
  name: review
  version: '1'
  examination: colonoscopy
  report_sections: [findings]
""",
    }.items():
        atomic_write_file(destination=module / name, content=(content.encode(),))
    with override_settings(TERMINOLOGY_ROOT=ensure_directory(tmp_path / "registry")):
        get_terminology_service.cache_clear()
        try:
            service = get_terminology_service()
            service.register_local("recommendations", "1.0.0", input_dirs=[module])
            kb = service.load("recommendations", "1.0.0")
            identity = KnowledgeBaseIdentity(
                knowledge_base_module="recommendations", knowledge_base_version="1.0.0"
            )
            (template,) = build_knowledge_base_graph_snapshot(
                kb, identity=identity
            ).report_templates
            yield PatientExamination.objects.create(
                patient=Patient.objects.create(patient_hash="p-recommendations"),
                examination=Examination.objects.get_or_create(name="colonoscopy")[0],
                **identity.model_dump(),
                report_draft={
                    "revision": 1,
                    "module_name": "recommendations",
                    "template_name": "review",
                    "template_identity": {
                        "module_name": "recommendations",
                        "knowledge_base_version": "1.0.0",
                        "template_version": template.version,
                        "template_hash": template.template_hash,
                        "lifecycle_status": "published",
                    },
                    "template_section_drafts": {
                        "findings": {"note": "🔍 Polyp klein."}
                    },
                    "report_text_mode": "generated",
                    "rendered_text": "Polyp",
                    "payload": {"patient_findings": []},
                },
            )
        finally:
            get_terminology_service.cache_clear()


@pytest.mark.parametrize(
    "data",
    [
        {"action": "accept"},
        {"action": "reject", "choice": "small"},
        {"action": "reject", "local_id": "bad"},
        {"action": "edit", "local_id": "uid"},
        {"action": "accept", "local_id": "uid", "model_id": "override"},
    ],
)
def test_review_rejects_malformed_decisions(data: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        FindingReview.model_validate({"revision": 1, "suggestion_id": "a" * 64, **data})


def test_exam_recommendations(
    api_client: APIClient, saved_exam: PatientExamination
) -> None:
    url = f"/api/patient-examinations/{saved_exam.pk}/finding-recommendations/"
    assert api_client.get(url).status_code in {401, 403}
    api_client.force_authenticate(
        user=User.objects.create_superuser(username="reviewer")
    )
    response = api_client.get(url)
    assert response.status_code == 200
    assert response["Cache-Control"] == "private, no-store"
    (candidate,) = response.json()["candidates"]
    assert candidate["start"] == 2 and candidate["end"] == 7
    assert candidate["confidence"] is None and candidate["evidence"] == "Polyp"
    assert candidate["source"] == "section_note"
    assert candidate["classifications"][0]["choice"] == "small"
    decision = {
        "action": "accept",
        "local_id": "uid",
        "revision": 1,
        "suggestion_id": candidate["id"],
    }
    assert (
        api_client.post(url, {**decision, "revision": 2}, format="json").status_code
        == 409
    )
    assert (
        api_client.post(
            url, {**decision, "suggestion_id": "a" * 64}, format="json"
        ).status_code
        == 409
    )
    assert (
        api_client.post(url, {**decision, "extra": True}, format="json").status_code
        == 400
    )
    for _ in range(2):
        assert api_client.post(url, decision, format="json").json() == {
            "recorded": True
        }
    feedback = FindingFeedback.objects.get()
    assert "evidence" not in str(feedback.event)
    assert "Polyp" not in str(feedback.event)
    with pytest.raises(ValidationError):
        feedback.save()
    with pytest.raises(ValidationError):
        FindingFeedback.objects.create(
            examination=saved_exam,
            reviewer=feedback.reviewer,
            event_key="b" * 64,
            event={"action": "reject"},
        )
    saved_exam.refresh_from_db()
    assert saved_exam.report_draft["payload"]["patient_findings"] == []
    assert api_client.get(url).json()["accepted"] == []
    draft = saved_exam.report_draft
    draft["payload"]["patient_findings"] = [{"local_id": "uid", "finding": "polyp"}]
    draft["expected_revision"] = draft.pop("revision")
    assert (
        api_client.put(
            url.replace("finding-recommendations", "draft"), draft, format="json"
        ).status_code
        == 200
    )
    result = api_client.get(url).json()
    assert result["candidates"] == []
    assert result["accepted"] == [{"local_id": "uid", "candidate": candidate}]
    selection = {**decision, "revision": 2, "classification": "size", "choice": "small"}
    assert api_client.post(url, selection, format="json").status_code == 200
    assert (
        api_client.post(
            url, {**selection, "choice": "large"}, format="json"
        ).status_code
        == 409
    )
    assert (
        api_client.post(
            url, {**selection, "action": "edit", "choice": "large"}, format="json"
        ).status_code
        == 200
    )
    assert FindingFeedback.objects.count() == 3


def test_rejection_and_changed_evidence(
    api_client: APIClient, saved_exam: PatientExamination
) -> None:
    url = f"/api/patient-examinations/{saved_exam.pk}/finding-recommendations/"
    api_client.force_authenticate(
        user=User.objects.create_superuser(username="reviewer")
    )
    (candidate,) = api_client.get(url).json()["candidates"]
    decision = {"action": "reject", "revision": 1, "suggestion_id": candidate["id"]}
    assert api_client.post(url, decision, format="json").status_code == 200
    assert api_client.get(url).json()["candidates"] == []
    for text in ("", "Kein Polyp", "Fraglich Polyp", "Polyp. Kein Polyp"):
        saved_exam.report_draft["template_section_drafts"]["findings"]["note"] = text
        saved_exam.save()
        assert api_client.get(url).json()["candidates"] == []
    assert api_client.post(url, decision, format="json").status_code == 409
    saved_exam.report_draft["template_identity"]["template_hash"] = "sha256:" + "a" * 64
    saved_exam.save()
    assert api_client.get(url).status_code == 409


def test_only_eligible_source_documents(
    api_client: APIClient,
    saved_exam: PatientExamination,
    source_documents: tuple[PatientExamination, RawPdfFile, RawPdfFile],
) -> None:
    examination, imported, generated = source_documents
    examination.knowledge_base_module = saved_exam.knowledge_base_module
    examination.knowledge_base_version = saved_exam.knowledge_base_version
    examination.report_draft = {
        **saved_exam.report_draft,
        "template_section_drafts": {},
    }
    examination.save()
    imported.anonymized_text = "Polyp"
    imported.save(update_fields=["anonymized_text"])
    generated.anonymized_text = "Polyp"
    generated.raw_meta = {"source": "patient_examination_report"}
    generated.save(update_fields=["anonymized_text", "raw_meta"])
    url = f"/api/patient-examinations/{examination.pk}/finding-recommendations/"
    api_client.force_authenticate(
        user=User.objects.create_user(username="other-center")
    )
    assert api_client.get(url).status_code in {403, 404}
    api_client.force_authenticate(
        user=User.objects.create_superuser(username="reviewer")
    )
    (candidate,) = api_client.get(url).json()["candidates"]
    assert candidate["source"] == "imported_report"
    assert candidate["source_document"] == str(imported.pk)
    decision = {"action": "reject", "revision": 1, "suggestion_id": candidate["id"]}
    assert api_client.post(url, decision, format="json").status_code == 200
    imported.anonymized_text = "Polyp klein"
    imported.save(update_fields=["anonymized_text"])
    assert api_client.post(url, decision, format="json").status_code == 409
