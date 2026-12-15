from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest
from django.contrib.auth.models import User
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework.views import APIView

from endoreg_db.models import (
    Center,
    Examination,
    Finding,
    FindingIntervention,
    Frame,
    ImageClassificationAnnotation,
    Label,
    Patient,
    PatientExamination,
    PatientFinding,
    PatientFindingIntervention,
    RawPdfFile,
    RawPdfState,
    VideoFile,
    VideoState,
)
from endoreg_db.models.other.gender import Gender
from endoreg_db.models.other.study_cohort import StudyCohort
from endoreg_db.serializers.patient.patient import PatientSerializer
from endoreg_db.services.studies.cohort import (
    StudyCohortFilters,
    build_study_cohort_payload,
)
from endoreg_db.services.studies.vocabulary import host_study_vocabulary
from endoreg_db.utils.file_operations import atomic_write_file
from endoreg_db.utils.hashs import get_bytes_hash
from tests.helpers.media_states import create_media_state


PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
VIDEO_BYTES = b"anonymized-video-study-fixture"


@pytest.mark.no_db
def test_pinned_vocabulary_rechecks_deployment_identity(tmp_path: Path) -> None:
    raw = b"schema_version: '1.0'\ngroups:\n  gender: [{value: other, de: Lokal, aliases: [host-code]}]\n"
    path = tmp_path / f"lux-{get_bytes_hash(raw)}.yml"
    atomic_write_file(destination=path, content=[raw])
    with override_settings(
        LX_DTYPES_TERMINOLOGY_IMPORT_ROOT=tmp_path,
        LX_DTYPES_STUDY_VOCABULARY_PATH=path,
    ):
        assert host_study_vocabulary().label("gender", "other") == "Lokal"
        cohort = StudyCohort(
            name="Collision",
            hypothesis="Reject ambiguous aliases",
            study_metadata={
                "vocabulary": {"gender": [{"value": "male", "aliases": ["host-code"]}]}
            },
        )
        with pytest.raises(ValidationError, match="conflicts with host"):
            cohort.clean()
        with override_settings(LX_DTYPES_TERMINOLOGY_IMPORT_ROOT=tmp_path.parent):
            with pytest.raises(ImproperlyConfigured):
                host_study_vocabulary()
        atomic_write_file(destination=path, content=[raw + b"\n"])
        with pytest.raises(ImproperlyConfigured):
            host_study_vocabulary()


@pytest.mark.django_db
def test_vocabulary_requires_authorized_cohort_and_real_gender_rows() -> None:
    client = APIClient()
    url = "/api/media/studies/vocabulary/"
    assert client.get(url).status_code in {401, 403}
    owner = User.objects.create_user(username="vocabulary", is_superuser=True)
    client.force_authenticate(owner)
    custom = Gender.objects.create(name="study-local")
    cohort = StudyCohort.objects.create(
        name="Vocabulary test",
        hypothesis="Confirm configured labels",
        created_by=owner,
        study_metadata={
            "vocabulary": {
                "gender": [
                    {
                        "value": "study-local",
                        "de": "Lokal",
                        "en": "Local",
                        "aliases": ["local-alias"],
                    },
                    {"value": "unavailable", "de": "Fehlt", "en": "Missing"},
                ]
            }
        },
    )
    scoped = {"cohort_id": cohort.pk}
    shared = client.get(url)
    assert shared.status_code == 200
    assert b"study-local" not in shared.content
    response = client.get(url, scoped)
    assert response.status_code == 200
    groups = {item["group"]: item["options"] for item in response.json()}
    genders = {item["value"]: item for item in groups["gender"]}
    assert genders["study-local"]["selectable"]
    assert not genders["unavailable"]["selectable"]
    assert not Gender.objects.filter(name="unavailable").exists()
    assert client.get(url, {"cohort_id": ""}).status_code == 400
    assert client.get(url + "?cohort_id=1&cohort_id=2").status_code == 400
    rows = client.get("/api/genders/", scoped).json()
    assert any(item["id"] == custom.pk and item["name_de"] == "Lokal" for item in rows)
    assert not any(
        item["id"] == custom.pk for item in client.get("/api/genders/").json()
    )
    request = APIView().initialize_request(
        APIRequestFactory().post(f"/api/patients/?cohort_id={cohort.pk}")
    )
    request.user = owner
    serializer = PatientSerializer(
        data={"gender": "local-alias"}, partial=True, context={"request": request}
    )
    assert serializer.is_valid(raise_exception=True)
    assert serializer.validated_data["gender"] == custom
    assert not PatientSerializer(
        data={"gender": "study-local"}, partial=True
    ).is_valid()
    client.force_authenticate(
        User.objects.create_user(username="other", is_superuser=True)
    )
    assert client.get(url, scoped).status_code == 403
    assert client.get("/api/genders/", scoped).status_code == 403


class StudyCohortPreviewViewTests(TestCase):
    def setUp(self) -> None:
        suffix = uuid4().hex[:10]
        self.center = Center.objects.create(
            name=f"study-center-{suffix}",
            display_name="Register Center",
        )
        self.examination = Examination.objects.create(name=f"colonoscopy-{suffix}")
        self.patient = Patient.objects.create(
            first_name="Pseudonym",
            last_name="Only",
            dob=date(1970, 1, 1),
            center=self.center,
            is_real_person=False,
            patient_hash=f"patient-hash-{uuid4().hex}",
        )
        self.patient_examination = PatientExamination.objects.create(
            patient=self.patient,
            examination=self.examination,
            date_start=date(2026, 6, 1),
            hash=f"case-hash-{uuid4().hex}",
        )

    def _validated_report(
        self,
        *,
        patient_examination: PatientExamination | None = None,
        raw_text: str = "SENTINEL RAW PHI",
    ) -> RawPdfFile:
        resolved_examination = patient_examination or self.patient_examination
        state = create_media_state(
            RawPdfState,
            anonymized=True,
            anonymization_validated=True,
            sensitive_meta_processed=True,
            processed_file_sha256=hashlib.sha256(PDF_BYTES).hexdigest(),
        )
        return RawPdfFile.objects.create(
            pdf_hash=hashlib.sha256(f"raw-{uuid4().hex}".encode()).hexdigest(),
            file=SimpleUploadedFile(
                f"raw-{uuid4().hex}.pdf",
                PDF_BYTES,
                content_type="application/pdf",
            ),
            processed_file=SimpleUploadedFile(
                f"processed-{uuid4().hex}.pdf",
                PDF_BYTES,
                content_type="application/pdf",
            ),
            state=state,
            patient=resolved_examination.patient,
            examination=resolved_examination,
            center=self.center,
            text=raw_text,
            anonymized_text="No identifying content",
            raw_meta={"document_type": "endoscopy-report"},
        )

    def _validated_video(
        self, *, patient_examination: PatientExamination | None = None
    ) -> VideoFile:
        resolved_examination = patient_examination or self.patient_examination
        state = create_media_state(
            VideoState,
            anonymized=True,
            anonymization_validated=True,
            sensitive_meta_processed=True,
            processed_file_sha256=hashlib.sha256(VIDEO_BYTES).hexdigest(),
        )
        return VideoFile.objects.create(
            center=self.center,
            raw_video_hash=hashlib.sha256(f"video-{uuid4().hex}".encode()).hexdigest(),
            processed_video_hash=hashlib.sha256(VIDEO_BYTES).hexdigest(),
            processed_file=SimpleUploadedFile(
                f"processed-{uuid4().hex}.mp4",
                VIDEO_BYTES,
                content_type="video/mp4",
            ),
            state=state,
            patient=resolved_examination.patient,
            examination=resolved_examination,
            original_file_name="SENTINEL-PATIENT-NAME.mp4",
        )

    def test_groups_only_validated_processed_report_and_video_by_pseudonymous_case(
        self,
    ) -> None:
        report = self._validated_report()
        video = self._validated_video()
        finding = Finding.objects.create(name=f"adenoma-{uuid4().hex[:8]}")
        patient_finding = PatientFinding.objects.create(
            patient_examination=self.patient_examination,
            finding=finding,
        )
        label = Label.objects.create(name=f"polyp-{uuid4().hex[:8]}")
        frame = Frame.objects.create(
            video=video,
            frame_number=42,
            relative_path="frame_0000042.jpg",
            timestamp=1.68,
        )
        ImageClassificationAnnotation.objects.create(
            frame=frame,
            label=label,
            value=True,
        )

        response = self.client.get(
            "/api/media/studies/cohort-preview/",
            {
                "date_from": "2026-01-01",
                "date_to": "2026-12-31",
                "center_key": self.center.center_key,
                "examination_name": self.examination.name,
                "document_type": "endoscopy-report",
                "finding": finding.name,
                "annotation_label": label.name,
                "has_report": "true",
                "has_video": "true",
            },
        )

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["schema_version"] == "1.1"
        assert payload["summary"] == {
            "case_count": 1,
            "patient_count": 1,
            "report_count": 1,
            "video_count": 1,
        }
        assert len(payload["cases"]) == 1
        case = payload["cases"][0]
        assert case["patient_examination_id"] == self.patient_examination.pk
        assert case["patient_examination_ids"] == [self.patient_examination.pk]
        assert case["examinations"] == [
            {
                "patient_examination_id": self.patient_examination.pk,
                "examination_name": self.examination.name,
                "examination_date": "2026-06-01",
                "findings": [
                    {
                        "patient_finding_id": patient_finding.pk,
                        "instance_id": str(patient_finding.instance_id),
                        "finding_id": finding.pk,
                        "finding_name": finding.name,
                        "finding_name_de": None,
                        "classifications": [],
                        "interventions": [],
                    }
                ],
            }
        ]
        assert case["patient_id"] == self.patient.pk
        assert case["center_keys"] == [self.center.center_key]
        assert case["findings"] == [finding.name]
        assert case["annotation_labels"] == [label.name]
        assert case["reports"] == [
            {
                "id": report.pk,
                "patient_examination_id": self.patient_examination.pk,
                "document_type": "endoscopy-report",
                "stream_url": (
                    "http://testserver/endoreg-api/media/pdfs/"
                    f"{report.pk}/stream/?type=processed"
                ),
                "availability": "local",
            }
        ]
        assert case["videos"] == [
            {
                "id": video.pk,
                "patient_examination_id": self.patient_examination.pk,
                "stream_url": (
                    "http://testserver/endoreg-api/media/videos/"
                    f"{video.pk}/hls/playlist.m3u8?type=processed"
                ),
                "availability": "local",
            }
        ]
        serialized = response.content.decode("utf-8")
        assert "SENTINEL RAW PHI" not in serialized
        assert "SENTINEL-PATIENT-NAME.mp4" not in serialized
        assert self.patient.first_name not in serialized
        assert self.patient.last_name not in serialized
        assert str(self.patient.dob) not in serialized

    def test_groups_follow_up_examinations_for_same_patient_identity_in_one_row(
        self,
    ) -> None:
        report = self._validated_report()
        duplicate_identity_record = Patient.objects.create(
            first_name=self.patient.first_name,
            last_name=self.patient.last_name,
            dob=self.patient.dob,
            center=self.center,
            is_real_person=False,
            patient_hash=self.patient.patient_hash,
        )
        follow_up = PatientExamination.objects.create(
            patient=duplicate_identity_record,
            examination=self.examination,
            date_start=date(2026, 8, 1),
            hash=f"follow-up-hash-{uuid4().hex}",
        )
        video = self._validated_video(patient_examination=follow_up)
        finding = Finding.objects.create(name="study_polyp")
        initial_finding = PatientFinding.objects.create(
            patient_examination=self.patient_examination, finding=finding
        )
        follow_up_finding = PatientFinding.objects.create(
            patient_examination=follow_up, finding=finding
        )
        intervention = FindingIntervention.objects.create(name="study_cold_snare")
        initial_intervention = PatientFindingIntervention.objects.create(
            finding=initial_finding, intervention=intervention, state="done"
        )

        payload = build_study_cohort_payload(StudyCohortFilters())
        assert payload["summary"] == {
            "case_count": 1,
            "patient_count": 1,
            "report_count": 1,
            "video_count": 1,
        }
        assert len(payload["cases"]) == 1
        case = payload["cases"][0]
        assert case["patient_id"] == follow_up.patient_id
        assert case["patient_examination_ids"] == [
            follow_up.pk,
            self.patient_examination.pk,
        ]
        assert [
            examination["examination_date"] for examination in case["examinations"]
        ] == [
            "2026-08-01",
            "2026-06-01",
        ]
        assert [row["id"] for row in case["reports"]] == [report.pk]
        assert [row["id"] for row in case["videos"]] == [video.pk]
        assert (
            case["reports"][0]["patient_examination_id"] == self.patient_examination.pk
        )
        assert case["videos"][0]["patient_examination_id"] == follow_up.pk
        assert case["findings"] == [finding.name]
        assert case["examinations"][0]["findings"] == [
            {
                "patient_finding_id": follow_up_finding.pk,
                "instance_id": str(follow_up_finding.instance_id),
                "finding_id": finding.pk,
                "finding_name": finding.name,
                "finding_name_de": None,
                "classifications": [],
                "interventions": [],
            }
        ]
        initial_summary = case["examinations"][1]["findings"][0]
        assert initial_summary["patient_finding_id"] == initial_finding.pk
        assert initial_summary["interventions"][0]["id"] == initial_intervention.pk
        assert (
            initial_summary["interventions"][0]["intervention_name"]
            == intervention.name
        )

    def test_excludes_real_patients_unvalidated_media_and_missing_integrity_hashes(
        self,
    ) -> None:
        unvalidated_state = create_media_state(
            RawPdfState,
            anonymized=True,
            anonymization_validated=False,
            processed_file_sha256=hashlib.sha256(PDF_BYTES).hexdigest(),
        )
        RawPdfFile.objects.create(
            pdf_hash=hashlib.sha256(f"unvalidated-{uuid4().hex}".encode()).hexdigest(),
            processed_file=SimpleUploadedFile(
                f"unvalidated-{uuid4().hex}.pdf",
                PDF_BYTES,
                content_type="application/pdf",
            ),
            state=unvalidated_state,
            patient=self.patient,
            examination=self.patient_examination,
            center=self.center,
        )
        missing_hash_state = create_media_state(
            VideoState,
            anonymized=True,
            anonymization_validated=True,
            processed_file_sha256="",
        )
        VideoFile.objects.create(
            center=self.center,
            raw_video_hash=hashlib.sha256(
                f"no-hash-{uuid4().hex}".encode()
            ).hexdigest(),
            processed_file=SimpleUploadedFile(
                f"no-hash-{uuid4().hex}.mp4",
                VIDEO_BYTES,
                content_type="video/mp4",
            ),
            state=missing_hash_state,
            patient=self.patient,
            examination=self.patient_examination,
        )

        real_patient = Patient.objects.create(
            first_name="Real",
            last_name="Person",
            center=self.center,
            is_real_person=True,
            patient_hash=f"real-{uuid4().hex}",
        )
        real_case = PatientExamination.objects.create(
            patient=real_patient,
            examination=self.examination,
            hash=f"real-case-{uuid4().hex}",
        )
        state = create_media_state(
            VideoState,
            anonymized=True,
            anonymization_validated=True,
            processed_file_sha256=hashlib.sha256(VIDEO_BYTES).hexdigest(),
        )
        VideoFile.objects.create(
            center=self.center,
            raw_video_hash=hashlib.sha256(
                f"real-video-{uuid4().hex}".encode()
            ).hexdigest(),
            processed_file=SimpleUploadedFile(
                f"real-{uuid4().hex}.mp4",
                VIDEO_BYTES,
                content_type="video/mp4",
            ),
            state=state,
            patient=real_patient,
            examination=real_case,
        )

        response = self.client.get("/api/media/studies/cohort-preview/")

        assert response.status_code == 200, response.content
        assert response.json()["summary"] == {
            "case_count": 0,
            "patient_count": 0,
            "report_count": 0,
            "video_count": 0,
        }
        assert response.json()["cases"] == []

    def test_candidate_scope_is_applied_before_preview_limit(self) -> None:
        self._validated_report()
        scoped = PatientExamination.objects.filter(pk=self.patient_examination.pk)
        payload = build_study_cohort_payload(
            StudyCohortFilters(limit=1), case_scope=scoped
        )
        assert [row["patient_examination_id"] for row in payload["cases"]] == [
            self.patient_examination.pk
        ]
        empty = build_study_cohort_payload(
            StudyCohortFilters(), case_scope=PatientExamination.objects.none()
        )
        assert empty["cases"] == []
        assert empty["summary"]["patient_count"] == 0

    def test_rejects_ambiguous_filters_and_unbounded_preview(self) -> None:
        invalid_bool = self.client.get(
            "/api/media/studies/cohort-preview/",
            {"has_report": "sometimes", "has_video": "possibly", "limit": "many"},
        )
        assert invalid_bool.status_code == 400
        assert invalid_bool.json()["error"] == "has_report must be true or false."

        invalid_dates = self.client.get(
            "/api/media/studies/cohort-preview/",
            {
                "date_from": "2026-12-31",
                "date_to": "2026-01-01",
                "has_report": "sometimes",
            },
        )
        assert invalid_dates.status_code == 400
        assert invalid_dates.json()["error"] == (
            "date_to must be greater than or equal to date_from."
        )

        malformed_date = self.client.get(
            "/api/media/studies/cohort-preview/",
            {"date_to": "someday", "has_report": "sometimes"},
        )
        assert malformed_date.status_code == 400
        assert malformed_date.json()["error"] == "date_to must use YYYY-MM-DD format."

        invalid_limit = self.client.get(
            "/api/media/studies/cohort-preview/", {"limit": "501"}
        )
        assert invalid_limit.status_code == 400
        assert invalid_limit.json()["error"] == "limit must be between 1 and 500."

    def test_accepts_python_integer_and_django_date_syntax(self) -> None:
        response = self.client.get(
            "/api/media/studies/cohort-preview/",
            {"date_from": "2026-W01-1", "has_report": " YeS ", "limit": "+١_٠"},
        )
        assert response.status_code == 200, response.content
        filters = response.json()["filters"]
        assert filters["date_from"] == "2025-12-29"
        assert filters["has_report"] is True
        assert filters["limit"] == 10
