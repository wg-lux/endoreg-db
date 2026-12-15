from __future__ import annotations

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from collections.abc import Callable
from datetime import date, datetime, time
from uuid import uuid4
import json
import pymupdf
import pytest
from django.http import HttpResponse
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client as DjangoClient
from django.utils import timezone
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response as DRFResponse
from rest_framework.test import APIRequestFactory, force_authenticate
from django.contrib.auth.models import User

from endoreg_db.models import (
    AnonymExaminationReport,
    Center,
    Examination,
    Gender,
    Patient,
    PatientExamination,
    PortalUserInfo,
    RawPdfFile,
    SensitiveMeta,
    VideoFile,
    Tag,
)
from endoreg_db.models.state.audit_ledger import AuditLedger, LedgerHead
from endoreg_db.services.cases.auto_resolution import (
    auto_resolve_media_case,
    correct_inferred_case_identity,
)
from endoreg_db.services.patient_identity.hash_aliases import record_patient_hash_alias
from endoreg_db.views.anonymization.validate import AnonymizationValidateView
from endoreg_db.services.media.state import update_media_state

MINIMAL_PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


@pytest.mark.django_db
class TestSensitiveMetadataEndpoints:
    @pytest.fixture
    def factory(self) -> APIRequestFactory:
        return APIRequestFactory()

    @pytest.fixture
    def user(self) -> User:
        return User.objects.create_user(username=f"sm-user-{uuid4().hex[:8]}")

    @pytest.fixture(autouse=True)
    def authenticate_center_user(
        self,
        client: DjangoClient,
        user: User,
        sensitive_meta: SensitiveMeta,
    ) -> None:
        portal_info = PortalUserInfo.objects.create(user=user)
        assert sensitive_meta.center is not None
        portal_info.centers.add(sensitive_meta.center)
        client.force_login(user)

    @pytest.fixture
    def sensitive_meta(self) -> SensitiveMeta:
        suffix = uuid4().hex[:8]
        patient = Patient.objects.create(
            first_name="Pseudo",
            last_name="Patient",
            patient_hash=f"sm-patient-{suffix}",
        )
        examination = PatientExamination.objects.create(patient=patient)
        gender = Gender.objects.create(name=f"gender-{suffix}")
        center = Center.objects.create(name=f"center-{suffix}")
        return SensitiveMeta.objects.create(
            patient_first_name="Max",
            patient_last_name="Mustermann",
            patient_dob=timezone.make_aware(datetime(1994, 3, 21, 0, 0)),
            examination_date=date(2025, 11, 27),
            examination_time=time(9, 30),
            casenumber=f"CASE-{suffix}",
            file_path="/tmp/some/file.pdf",
            pseudo_patient=patient,
            pseudo_examination=examination,
            patient_gender=gender,
            center=center,
            examiner_first_name="Dr.",
            examiner_last_name="Examiner",
        )

    @pytest.fixture
    def video(self, sensitive_meta: SensitiveMeta) -> VideoFile:
        center = sensitive_meta.center
        assert center is not None
        return VideoFile.objects.create(
            center=center,
            sensitive_meta=sensitive_meta,
            raw_video_hash=f"video-sm-{uuid4().hex}",
            original_file_name="sm-video.mp4",
        )

    @pytest.fixture
    def pdf(self, sensitive_meta: SensitiveMeta) -> RawPdfFile:
        return RawPdfFile.objects.create(
            pdf_hash=f"pdf-sm-{uuid4().hex}",
            file=SimpleUploadedFile(
                name=f"sm-{uuid4().hex}.pdf",
                content=MINIMAL_PDF_BYTES,
                content_type="application/pdf",
            ),
            sensitive_meta=sensitive_meta,
            raw_meta={"document_type": "report_draft"},
        )

    def _call_view(
        self,
        view: Callable[..., HttpResponse],
        request: Request,
        **kwargs: object,
    ) -> DRFResponse:
        response = view(request, **kwargs)
        assert isinstance(response, DRFResponse)
        return response

    @pytest.fixture
    def consistent_case(self, sensitive_meta: SensitiveMeta) -> SensitiveMeta:
        patient = sensitive_meta.pseudo_patient
        examination = sensitive_meta.pseudo_examination
        assert patient is not None and examination is not None
        Patient.objects.filter(pk=patient.pk).update(
            patient_hash="a" * 64, center=sensitive_meta.center, is_real_person=False
        )
        PatientExamination.objects.filter(pk=examination.pk).update(hash="b" * 64)
        SensitiveMeta.objects.filter(pk=sensitive_meta.pk).update(
            patient_hash="a" * 64, examination_hash="b" * 64
        )
        sensitive_meta.refresh_from_db()
        return sensitive_meta

    @pytest.mark.parametrize(
        "conflict",
        [
            "patient",
            "examination_patient",
            "hash_owner",
            "examination_hash",
            "center",
            "media_patient",
        ],
    )
    def test_auto_case_rejects_conflicting_identity_without_mutation(
        self, video: VideoFile, consistent_case: SensitiveMeta, conflict: str
    ) -> None:
        other = Patient.objects.create(
            patient_hash="c" * 64, center=consistent_case.center, is_real_person=False
        )
        if conflict == "patient":
            SensitiveMeta.objects.filter(pk=consistent_case.pk).update(
                pseudo_patient=other
            )
        elif conflict == "examination_patient":
            PatientExamination.objects.filter(
                pk=consistent_case.pseudo_examination_id
            ).update(patient=other)
        elif conflict == "hash_owner":
            PatientExamination.objects.filter(
                pk=consistent_case.pseudo_examination_id
            ).update(patient=other)
            SensitiveMeta.objects.filter(pk=consistent_case.pk).update(
                pseudo_examination=None
            )
        elif conflict == "examination_hash":
            SensitiveMeta.objects.filter(pk=consistent_case.pk).update(
                examination_hash="d" * 64
            )
        elif conflict == "center":
            video.center = Center.objects.create(name=f"other-{uuid4().hex}")
            video.save(update_fields=["center"])
        else:
            video.patient = other
            video.save(update_fields=["patient"])
        video.refresh_from_db()
        before_meta = video.meta
        before_patient = video.patient_id
        before_count = PatientExamination.objects.count()
        with pytest.raises(ValueError):
            auto_resolve_media_case(media_type="video", media_obj=video)
        video.refresh_from_db()
        assert video.examination_id is None
        assert video.patient_id == before_patient
        assert video.meta == before_meta
        assert PatientExamination.objects.count() == before_count

    @pytest.mark.parametrize("historical", [False, True])
    def test_auto_case_resolves_center_scoped_identity_idempotently(
        self, video: VideoFile, consistent_case: SensitiveMeta, historical: bool
    ) -> None:
        patient = consistent_case.pseudo_patient
        assert patient is not None and consistent_case.center is not None
        if historical:
            record_patient_hash_alias(
                patient=patient,
                center=consistent_case.center,
                patient_hash="a" * 64,
                salt_fingerprint="f" * 64,
            )
            Patient.objects.filter(pk=patient.pk).update(patient_hash="e" * 64)
        video.refresh_from_db()
        first = auto_resolve_media_case(media_type="video", media_obj=video)
        second = auto_resolve_media_case(media_type="video", media_obj=video)
        assert first.patient_examination is not None
        assert first.patient_examination.pk == consistent_case.pseudo_examination_id
        assert second.patient_examination == first.patient_examination
        assert first.created is second.created is False
        video.refresh_from_db()
        assert video.patient_id == patient.pk

    @pytest.mark.parametrize("explicit", [False, True])
    def test_auto_case_preserves_only_explicit_conflicting_link(
        self, video: VideoFile, consistent_case: SensitiveMeta, explicit: bool
    ) -> None:
        other = PatientExamination.objects.create(
            patient=consistent_case.pseudo_patient, hash="d" * 64
        )
        video.examination = other
        video.meta = {"case_resolution": {"is_explicitly_resolved": explicit}}
        video.save(update_fields=["examination", "meta"])
        video.refresh_from_db()
        previous_meta = video.meta
        if explicit:
            result = auto_resolve_media_case(media_type="video", media_obj=video)
            assert result.patient_examination == other
            assert result.reason == "already_linked"
        else:
            with pytest.raises(ValueError, match="Linked examination conflicts"):
                auto_resolve_media_case(media_type="video", media_obj=video)
        video.refresh_from_db()
        assert video.examination_id == other.pk
        assert video.meta == previous_meta

    def test_auto_case_rejects_pdf_center_conflict(
        self, pdf: RawPdfFile, consistent_case: SensitiveMeta
    ) -> None:
        foreign_center = Center.objects.create(name=f"foreign-{uuid4().hex}")
        RawPdfFile.objects.filter(pk=pdf.pk).update(center=foreign_center)
        pdf.refresh_from_db()
        with pytest.raises(ValueError, match="centers conflict"):
            auto_resolve_media_case(media_type="pdf", media_obj=pdf)
        pdf.refresh_from_db()
        assert pdf.center_id == foreign_center.pk
        assert pdf.examination_id == consistent_case.pseudo_examination_id

    @pytest.mark.parametrize("preexisting_conflict", [False, True])
    def test_metadata_correction_rejects_inconsistent_identity_atomically(
        self,
        pdf: RawPdfFile,
        consistent_case: SensitiveMeta,
        preexisting_conflict: bool,
    ) -> None:
        if preexisting_conflict:
            other = PatientExamination.objects.create(
                patient=consistent_case.pseudo_patient, hash="d" * 64
            )
            RawPdfFile.objects.filter(pk=pdf.pk).update(examination=other)
        pdf.refresh_from_db()
        previous_examination_id = pdf.examination_id
        entered = False
        with pytest.raises(ValueError):
            with correct_inferred_case_identity(media_type="pdf", media_obj=pdf):
                entered = True
                SensitiveMeta.objects.filter(pk=consistent_case.pk).update(
                    examination_hash="", pseudo_examination=None
                )
                assert pdf.sensitive_meta is not None
                pdf.sensitive_meta.refresh_from_db()
        assert entered is not preexisting_conflict
        pdf.refresh_from_db()
        consistent_case.refresh_from_db()
        assert pdf.examination_id == previous_examination_id
        assert consistent_case.examination_hash == "b" * 64

    def _require_sensitive_meta(
        self, sensitive_meta: SensitiveMeta | None
    ) -> SensitiveMeta:
        assert sensitive_meta is not None
        return sensitive_meta

    def _require_anonym_report(
        self, report: AnonymExaminationReport | None
    ) -> AnonymExaminationReport:
        assert report is not None
        return report

    def _require_report_type_name(self, report: AnonymExaminationReport) -> str:
        report_type = report.type
        assert report_type is not None
        return str(report_type.name)

    def test_get_video_sensitive_metadata_success(
        self, client: DjangoClient, video: VideoFile
    ) -> None:
        response = client.get(f"/api/media/videos/{video.pk}/sensitive-metadata/")

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["patient_first_name"] == "Max"
        assert payload["patient_last_name"] == "Mustermann"
        assert (
            payload["pseudo_patient_id"]
            == self._require_sensitive_meta(video.sensitive_meta).pseudo_patient_id
        )
        assert (
            payload["pseudo_examination_id"]
            == self._require_sensitive_meta(video.sensitive_meta).pseudo_examination_id
        )
        assert "patient_hash_display" not in payload
        assert "examination_hash_display" not in payload

    def test_get_video_sensitive_metadata_includes_tags_and_validation_comment(
        self, client: DjangoClient, video: VideoFile
    ) -> None:
        assert video.sensitive_meta is not None
        review_tag = Tag.objects.create(name="Nochmal Überprüfen")
        excluded_tag = Tag.objects.create(name="Ausgeschlossen")
        self._require_sensitive_meta(video.sensitive_meta).tags.set(
            [review_tag, excluded_tag]
        )
        self._require_sensitive_meta(
            video.sensitive_meta
        ).validation_comment = "Freitext zur Nachkontrolle"
        self._require_sensitive_meta(video.sensitive_meta).save(
            update_fields=["validation_comment"]
        )

        response = client.get(f"/api/media/videos/{video.pk}/sensitive-metadata/")

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["validation_comment"] == "Freitext zur Nachkontrolle"
        assert sorted(payload["tags"]) == ["Ausgeschlossen", "Nochmal Überprüfen"]

    def test_patch_video_sensitive_metadata(
        self, client: DjangoClient, video: VideoFile
    ) -> None:
        response = client.patch(
            f"/api/media/videos/{video.pk}/sensitive-metadata/",
            data={"patient_first_name": "Anna"},
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["video_id"] == video.pk
        assert payload["sensitive_meta"]["patient_first_name"] == "Anna"

    def test_patch_video_sensitive_metadata_updates_relations_and_false_flag(
        self, client: DjangoClient, video: VideoFile
    ) -> None:
        suffix = uuid4().hex[:8]
        center = Center.objects.create(name=f"updated-center-{suffix}")
        gender = Gender.objects.create(name=f"updated-gender-{suffix}")
        sensitive_meta = self._require_sensitive_meta(video.sensitive_meta)
        state = sensitive_meta.get_or_create_state()
        state.dob_verified = True
        state.names_verified = True
        state.save(update_fields=["dob_verified", "names_verified"])

        response = client.patch(
            f"/api/media/videos/{video.pk}/sensitive-metadata/",
            data={
                "center_name": center.name,
                "patient_gender_name": gender.name,
                "dob_verified": False,
                "unknown_legacy_field": "ignored",
            },
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        sensitive_meta.refresh_from_db()
        state.refresh_from_db()
        assert sensitive_meta.center_id == center.pk
        assert sensitive_meta.patient_gender_id == gender.pk
        assert state.dob_verified is False
        assert state.names_verified is True

    def test_patch_video_sensitive_metadata_maps_missing_relation_errors(
        self, client: DjangoClient, video: VideoFile
    ) -> None:
        response = client.patch(
            f"/api/media/videos/{video.pk}/sensitive-metadata/",
            data={"center_name": "missing-center"},
            content_type="application/json",
        )

        assert response.status_code == 400, response.content
        assert response.json() == {
            "center_name": ["Center 'missing-center' does not exist."]
        }

    def test_verify_video_sensitive_metadata(
        self, client: DjangoClient, video: VideoFile
    ) -> None:
        response = client.post(
            f"/api/media/videos/{video.pk}/sensitive-metadata/verify/",
            data={"dob_verified": True, "names_verified": False},
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["video_id"] == video.pk
        assert payload["message"] == "Verification state updated successfully"
        assert payload["sensitive_meta"]["dob_verified"] is True
        assert payload["sensitive_meta"]["names_verified"] is False
        assert payload["state_verified"] is False

    def test_verify_video_sensitive_metadata_rejects_missing_valid_flag(
        self, client: DjangoClient, video: VideoFile
    ) -> None:
        response = client.post(
            f"/api/media/videos/{video.pk}/sensitive-metadata/verify/",
            data={"dob_verified": "on", "names_verified": "off"},
            content_type="application/json",
        )

        assert response.status_code == 400, response.content
        assert response.json() == {
            "error": "At least one of dob_verified or names_verified must be provided"
        }

    def test_get_pdf_sensitive_metadata_success(
        self, client: DjangoClient, pdf: RawPdfFile
    ) -> None:
        response = client.get(f"/api/media/pdfs/{pdf.pk}/sensitive-metadata/")

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["patient_first_name"] == "Max"
        assert payload["patient_last_name"] == "Mustermann"
        assert (
            payload["pseudo_patient_id"]
            == self._require_sensitive_meta(pdf.sensitive_meta).pseudo_patient_id
        )
        assert (
            payload["pseudo_examination_id"]
            == self._require_sensitive_meta(pdf.sensitive_meta).pseudo_examination_id
        )

    def test_get_video_case_resolution_success(
        self, client: DjangoClient, video: VideoFile
    ) -> None:
        response = client.get(f"/api/media/videos/{video.pk}/case-resolution/")

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["media_type"] == "video"
        assert payload["media_id"] == video.pk
        assert payload["sensitive_meta_id"] == video.sensitive_meta_id
        assert (
            payload["pseudo_patient"]["id"]
            == self._require_sensitive_meta(video.sensitive_meta).pseudo_patient_id
        )
        assert (
            payload["pseudo_examination"]["id"]
            == self._require_sensitive_meta(video.sensitive_meta).pseudo_examination_id
        )
        assert payload["match_status"] == "suggested"
        assert payload["is_explicitly_resolved"] is False
        assert payload["linked_patient_examination_id"] is None
        assert (
            payload["recommended_patient_examination_id"]
            == self._require_sensitive_meta(video.sensitive_meta).pseudo_examination_id
        )

    def test_get_pdf_case_resolution_success(
        self, client: DjangoClient, pdf: RawPdfFile
    ) -> None:
        response = client.get(f"/api/media/pdfs/{pdf.pk}/case-resolution/")

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["media_type"] == "pdf"
        assert payload["media_id"] == pdf.pk
        assert payload["sensitive_meta_id"] == pdf.sensitive_meta_id
        assert payload["match_status"] == "linked"
        assert payload["is_explicitly_resolved"] is False
        assert payload["linked_patient_examination_id"] == pdf.examination_id
        assert (
            payload["pseudo_examination"]["linked_patient_examination_id"]
            == pdf.examination_id
        )
        assert (
            payload["patient_examination_matches"][0]["id"]
            == self._require_sensitive_meta(pdf.sensitive_meta).pseudo_examination_id
        )

    def test_get_pdf_case_resolution_unresolved_when_no_hash_matches(
        self, client: DjangoClient, pdf: RawPdfFile
    ) -> None:
        SensitiveMeta.objects.filter(pk=pdf.sensitive_meta_id).update(
            patient_hash=f"no-patient-match-{uuid4().hex}",
            examination_hash=f"no-examination-match-{uuid4().hex}",
        )
        pdf.refresh_from_db()
        self._require_sensitive_meta(pdf.sensitive_meta).refresh_from_db()

        response = client.get(f"/api/media/pdfs/{pdf.pk}/case-resolution/")

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["match_status"] == "linked"
        assert payload["linked_patient_examination_id"] == pdf.examination_id

    @pytest.mark.parametrize("previously_linked", [False, True])
    def test_validate_video_auto_links_exact_case_match_and_updates_read_side(
        self,
        client: DjangoClient,
        factory: APIRequestFactory,
        user: User,
        video: VideoFile,
        previously_linked: bool,
    ) -> None:
        if previously_linked:
            sensitive_meta = self._require_sensitive_meta(video.sensitive_meta)
            video.patient = sensitive_meta.pseudo_patient
            video.examination = sensitive_meta.pseudo_examination
            video.save(update_fields=["patient", "examination"])
        validation_payload = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "file_type": "video",
        }

        validation_request = factory.post(
            f"/api/anonymization/{video.pk}/validate/",
            data=validation_payload,
            format="json",
        )
        force_authenticate(validation_request, user=user)
        validation_view = AnonymizationValidateView.as_view()
        response = self._call_view(
            validation_view, validation_request, file_id=video.pk
        )

        data = json.loads(response.content)

        assert response.status_code == status.HTTP_200_OK

        video.refresh_from_db()
        assert (
            video.examination_id
            == self._require_sensitive_meta(video.sensitive_meta).pseudo_examination_id
        )
        assert (
            video.patient_id
            == self._require_sensitive_meta(video.sensitive_meta).pseudo_patient_id
        )
        assert data["case_resolution"]["status"] == "linked"
        assert (
            data["case_resolution"]["patient_examination_id"]
            == self._require_sensitive_meta(video.sensitive_meta).pseudo_examination_id
        )
        assert data["case_resolution"]["created"] is False
        assert data["case_resolution"]["reason"] in {
            "matched_by_hash",
            "already_linked",
        }
        sensitive_meta = self._require_sensitive_meta(video.sensitive_meta)
        assert video.examination is not None
        assert video.examination.hash == sensitive_meta.examination_hash
        assert video.examination.date_start == date(2024, 2, 15)
        identity_commit = AuditLedger.objects.filter(
            object_type="SensitiveMeta",
            object_pk=str(sensitive_meta.pk),
            action="identity_committed",
        ).latest("ts")
        assert identity_commit.data["examination_hash"] == video.examination.hash

        read_response = client.get(f"/api/media/videos/{video.pk}/case-resolution/")

        assert read_response.status_code == 200, read_response.content
        read_payload = read_response.json()
        assert read_payload["match_status"] == "linked"
        assert read_payload["is_explicitly_resolved"] is False
        assert read_payload["is_auto_resolved"] is True
        assert (
            read_payload["linked_patient_examination_id"]
            == self._require_sensitive_meta(video.sensitive_meta).pseudo_examination_id
        )
        assert (
            read_payload["pseudo_examination"]["linked_patient_examination_id"]
            == self._require_sensitive_meta(video.sensitive_meta).pseudo_examination_id
        )

    def test_post_video_case_resolution_attach_existing(
        self, client: DjangoClient, video: VideoFile
    ) -> None:
        target_patient = Patient.objects.create(
            first_name="Attach",
            last_name="Target",
            patient_hash=f"attach-patient-{uuid4().hex[:8]}",
        )
        target_patient_examination = PatientExamination.objects.create(
            patient=target_patient
        )

        response = client.post(
            f"/api/media/videos/{video.pk}/case-resolution/",
            data={
                "action": "attach",
                "patient_examination_id": target_patient_examination.pk,
            },
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        payload = response.json()
        video.refresh_from_db()
        target_patient_examination.refresh_from_db()

        assert payload["action"] == "attach"
        assert payload["status"] == "linked"
        assert payload["created"] is False
        assert payload["patient_examination_id"] == target_patient_examination.pk
        assert payload["patient_id"] == target_patient.pk
        assert (
            payload["case_resolution"]["pseudo_examination"][
                "linked_patient_examination_id"
            ]
            == target_patient_examination.pk
        )
        assert payload["case_resolution"]["match_status"] == "linked"
        assert payload["case_resolution"]["is_explicitly_resolved"] is True
        assert video.examination_id == target_patient_examination.pk
        assert video.patient_id == target_patient.pk
        assert list(
            target_patient_examination.video_files.values_list("id", flat=True)
        ) == [video.pk]

    def test_post_pdf_case_resolution_create_new(
        self, client: DjangoClient, pdf: RawPdfFile
    ) -> None:
        examination = Examination.objects.create(name=f"colonoscopy-{uuid4().hex[:8]}")
        pdf.anonymized_text = "Latest corrected text for explicit create"
        pdf.save(update_fields=["anonymized_text"])

        response = client.post(
            f"/api/media/pdfs/{pdf.pk}/case-resolution/",
            data={
                "action": "create",
                "patient_id": self._require_sensitive_meta(
                    pdf.sensitive_meta
                ).pseudo_patient_id,
                "examination_name": examination.name,
                "date_start": "2025-11-28",
            },
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        payload = response.json()
        pdf.refresh_from_db()
        created_patient_examination = PatientExamination.objects.get(
            pk=payload["patient_examination_id"]
        )

        assert payload["action"] == "create"
        assert payload["status"] == "linked"
        assert payload["created"] is True
        assert (
            payload["patient_id"]
            == self._require_sensitive_meta(pdf.sensitive_meta).pseudo_patient_id
        )
        assert (
            created_patient_examination.patient_id
            == self._require_sensitive_meta(pdf.sensitive_meta).pseudo_patient_id
        )
        assert created_patient_examination.examination_id == examination.pk
        assert str(created_patient_examination.date_start) == "2025-11-28"
        assert pdf.examination_id == created_patient_examination.pk
        assert (
            pdf.patient_id
            == self._require_sensitive_meta(pdf.sensitive_meta).pseudo_patient_id
        )
        assert pdf.anonym_examination_report_id is not None
        assert (
            self._require_report_type_name(
                self._require_anonym_report(pdf.anonym_examination_report)
            )
            == "report_draft"
        )
        assert (
            self._require_anonym_report(pdf.anonym_examination_report).text
            == "Latest corrected text for explicit create"
        )
        assert payload["case_resolution"]["match_status"] == "linked"
        assert payload["case_resolution"]["is_explicitly_resolved"] is True

    def test_post_pdf_case_resolution_create_new_patient_and_examination(
        self, client: DjangoClient, pdf: RawPdfFile
    ) -> None:
        examination = Examination.objects.create(name=f"gastroscopy-{uuid4().hex[:8]}")
        gender, _ = Gender.objects.get_or_create(name="female")
        meta = self._require_sensitive_meta(pdf.sensitive_meta)
        SensitiveMeta.objects.filter(pk=meta.pk).update(patient_gender=gender)
        meta.refresh_from_db()

        response = client.post(
            f"/api/media/pdfs/{pdf.pk}/case-resolution/",
            data={
                "action": "create",
                "new_patient": {
                    "first_name": "Erika",
                    "last_name": "Neu",
                    "dob": "1980-05-04",
                },
                "examination_name": examination.name,
                "date_start": "2025-11-29",
            },
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        payload = response.json()
        pdf.refresh_from_db()

        created_patient = Patient.objects.get(pk=payload["patient_id"])
        created_patient_examination = PatientExamination.objects.get(
            pk=payload["patient_examination_id"]
        )

        assert created_patient.first_name == "Erika"
        assert created_patient.last_name == "Neu"
        assert str(created_patient.dob) == "1980-05-04"
        assert (
            created_patient.center_id
            == self._require_sensitive_meta(pdf.sensitive_meta).center_id
        )
        assert (
            created_patient.gender_id
            == self._require_sensitive_meta(pdf.sensitive_meta).patient_gender_id
        )
        assert created_patient_examination.patient_id == created_patient.pk
        assert created_patient_examination.examination_id == examination.pk
        assert pdf.patient_id == created_patient.pk
        assert pdf.examination_id == created_patient_examination.pk
        assert pdf.anonym_examination_report_id is not None

    def test_post_pdf_case_resolution_create_requires_explicit_patient_and_examination(
        self, client: DjangoClient, pdf: RawPdfFile
    ) -> None:
        response = client.post(
            f"/api/media/pdfs/{pdf.pk}/case-resolution/",
            data={"action": "create"},
            content_type="application/json",
        )

        assert response.status_code == 400, response.content
        payload = response.json()
        assert payload["error"] == "Invalid case resolution payload"

    def test_post_pdf_case_resolution_attach_without_document_type_rolls_back_link(
        self, client: DjangoClient, pdf: RawPdfFile
    ) -> None:
        original_examination_id = pdf.examination_id
        original_patient_id = pdf.patient_id
        pdf.raw_meta = {}
        pdf.save(update_fields=["raw_meta"])
        target_examination = PatientExamination.objects.create(
            patient=self._require_sensitive_meta(pdf.sensitive_meta).pseudo_patient
        )

        response = client.post(
            f"/api/media/pdfs/{pdf.pk}/case-resolution/",
            data={"action": "attach", "patient_examination_id": target_examination.pk},
            content_type="application/json",
        )

        assert response.status_code == 400, response.content
        payload = response.json()
        assert payload["error"] == "Case resolution failed"

        pdf.refresh_from_db()
        assert pdf.examination_id == original_examination_id
        assert pdf.patient_id == original_patient_id
        assert pdf.anonym_examination_report_id is None

    def test_post_video_case_resolution_defer(
        self, client: DjangoClient, video: VideoFile
    ) -> None:
        response = client.post(
            f"/api/media/videos/{video.pk}/case-resolution/",
            data={"action": "defer"},
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        payload = response.json()
        video.refresh_from_db()

        assert payload["action"] == "defer"
        assert payload["status"] == "deferred"
        assert payload["patient_examination_id"] is None
        assert payload["case_resolution"]["match_status"] == "deferred"
        assert payload["case_resolution"]["is_explicitly_resolved"] is False
        assert payload["case_resolution"]["is_deferred"] is True
        assert video.examination_id is None

        read_response = client.get(f"/api/media/videos/{video.pk}/case-resolution/")

        assert read_response.status_code == 200, read_response.content
        read_payload = read_response.json()
        assert read_payload["match_status"] == "deferred"
        assert read_payload["is_deferred"] is True
        assert read_payload["linked_patient_examination_id"] is None

    def test_post_video_case_resolution_attach_keeps_existing_video(
        self, client: DjangoClient, video: VideoFile, sensitive_meta: SensitiveMeta
    ) -> None:
        occupied_patient_examination = PatientExamination.objects.create(
            patient=self._require_sensitive_meta(sensitive_meta).pseudo_patient,
        )
        other_video = VideoFile.objects.create(
            center=video.center,
            raw_video_hash=f"video-sm-{uuid4().hex}",
            original_file_name="other-video.mp4",
            patient=self._require_sensitive_meta(sensitive_meta).pseudo_patient,
            examination=occupied_patient_examination,
        )

        response = client.post(
            f"/api/media/videos/{video.pk}/case-resolution/",
            data={
                "action": "attach",
                "patient_examination_id": occupied_patient_examination.pk,
            },
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        video.refresh_from_db()
        assert video.examination_id == occupied_patient_examination.pk
        assert set(
            occupied_patient_examination.video_files.values_list("id", flat=True)
        ) == {video.pk, other_video.pk}

    def test_post_video_case_resolution_attach_has_no_report_side_effect(
        self, client: DjangoClient, video: VideoFile
    ) -> None:
        target_patient = Patient.objects.create(
            first_name="Video",
            last_name="Target",
            patient_hash=f"video-target-{uuid4().hex[:8]}",
        )
        target_patient_examination = PatientExamination.objects.create(
            patient=target_patient
        )
        report_count_before = AnonymExaminationReport.objects.count()

        response = client.post(
            f"/api/media/videos/{video.pk}/case-resolution/",
            data={
                "action": "attach",
                "patient_examination_id": target_patient_examination.pk,
            },
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        video.refresh_from_db()
        assert video.examination_id == target_patient_examination.pk
        assert AnonymExaminationReport.objects.count() == report_count_before

    def test_pdf_validation_auto_resolves_case_and_materializes_report(
        self,
        client: DjangoClient,
        factory: APIRequestFactory,
        user: User,
        pdf: RawPdfFile,
    ) -> None:
        with pymupdf.open() as document:
            page = document.new_page()
            page.insert_text((72, 72), "Latest validated report text")
            pdf.processed_file.save(
                "validated-report.pdf",
                SimpleUploadedFile(
                    "validated-report.pdf",
                    document.tobytes(),
                    content_type="application/pdf",
                ),
            )
        state = pdf.get_or_create_state()
        update_media_state(
            state,
            changes={
                "processing_started": True,
                "anonymized": True,
                "sensitive_meta_processed": True,
            },
        )
        validation_payload = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "patient_gender": "männlich",
            "casenumber": "12345",
            "anonymized_text": "Latest validated report text",
            "file_type": "pdf",
            "document_type": "report_final",
        }

        validation_request = factory.post(
            f"/api/anonymization/{pdf.pk}/validate/",
            data=validation_payload,
            format="json",
        )
        force_authenticate(validation_request, user=user)
        validation_view = AnonymizationValidateView.as_view()
        response = self._call_view(validation_view, validation_request, file_id=pdf.pk)

        data = json.loads(response.content)

        assert response.status_code == status.HTTP_200_OK, data

        pdf.refresh_from_db()
        identity_commit = AuditLedger.objects.filter(
            object_type="SensitiveMeta",
            object_pk=str(pdf.sensitive_meta_id),
            action="identity_committed",
        ).latest("ts")
        linked_patient_examination_id = data["case_resolution"][
            "patient_examination_id"
        ]
        assert pdf.anonymized_text == "Latest validated report text"
        assert data["case_resolution"]["status"] == "linked"
        assert linked_patient_examination_id == pdf.examination_id
        assert data["case_resolution"]["created"] is False
        assert data["case_resolution"]["reason"] in {
            "matched_by_hash",
            "already_linked",
        }
        assert pdf.examination_id is not None
        assert pdf.patient_id is not None
        assert pdf.anonym_examination_report_id is not None
        assert isinstance(pdf.raw_meta, dict)
        assert (
            pdf.raw_meta["examination_hash"]
            == self._require_sensitive_meta(pdf.sensitive_meta).examination_hash
        )
        assert (
            identity_commit.data["examination_hash"]
            == self._require_sensitive_meta(pdf.sensitive_meta).examination_hash
        )
        assert (
            identity_commit.data["linked_patient_examination_id"]
            == linked_patient_examination_id
        )
        assert len(identity_commit.hash) == 64
        assert len(identity_commit.prev_hash) == 64
        assert AuditLedger.verify_chain() is True
        ledger_head = LedgerHead.objects.get(pk=1)
        assert ledger_head.current_hash == identity_commit.hash
        assert ledger_head.last_entry_id == identity_commit.pk
        assert (
            pdf.raw_meta["pseudo_examination_id"]
            == self._require_sensitive_meta(pdf.sensitive_meta).pseudo_examination_id
        )
        assert (
            self._require_anonym_report(pdf.anonym_examination_report).text
            == "Latest validated report text"
        )
        assert (
            self._require_anonym_report(
                pdf.anonym_examination_report
            ).patient_examination_id
            == linked_patient_examination_id
        )

        read_response = client.get(f"/api/media/pdfs/{pdf.pk}/case-resolution/")

        assert read_response.status_code == 200, read_response.content
        read_payload = read_response.json()
        assert read_payload["match_status"] == "linked"
        assert read_payload["is_explicitly_resolved"] is False
        assert read_payload["is_auto_resolved"] is True
        assert (
            read_payload["linked_patient_examination_id"]
            == linked_patient_examination_id
        )
        assert (
            read_payload["pseudo_examination"]["linked_patient_examination_id"]
            == linked_patient_examination_id
        )

    def test_create_anonymized_record_preserves_validated_identity(
        self, sensitive_meta: SensitiveMeta
    ) -> None:
        committed_identity = {
            "patient_hash": sensitive_meta.patient_hash,
            "examination_hash": sensitive_meta.examination_hash,
            "pseudo_patient_id": sensitive_meta.pseudo_patient_id,
            "pseudo_examination_id": sensitive_meta.pseudo_examination_id,
        }

        sensitive_meta.create_anonymized_record()
        sensitive_meta.refresh_from_db()

        assert sensitive_meta.patient_hash == committed_identity["patient_hash"]
        assert sensitive_meta.examination_hash == committed_identity["examination_hash"]
        assert (
            sensitive_meta.pseudo_patient_id == committed_identity["pseudo_patient_id"]
        )
        assert (
            sensitive_meta.pseudo_examination_id
            == committed_identity["pseudo_examination_id"]
        )

    def test_ledger_integrity_detects_tampering(self, user: User) -> None:
        first = AuditLedger.append_identity_commit(
            user=user,
            object_type="SensitiveMeta",
            object_pk="1",
            data={"payload_hash": "first", "examination_hash": "exam-1"},
        )
        second = AuditLedger.append_identity_commit(
            user=user,
            object_type="SensitiveMeta",
            object_pk="2",
            data={"payload_hash": "second", "examination_hash": "exam-2"},
        )

        assert first is not None
        assert second is not None
        assert AuditLedger.verify_chain() is True

        AuditLedger.objects.filter(pk=first.pk).update(
            data={"payload_hash": "tampered", "examination_hash": "exam-1"}
        )

        assert AuditLedger.verify_chain() is False

    def test_patch_pdf_sensitive_metadata(
        self, client: DjangoClient, pdf: RawPdfFile
    ) -> None:
        response = client.patch(
            f"/api/media/pdfs/{pdf.pk}/sensitive-metadata/",
            data={"patient_first_name": "Anna"},
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["pdf_id"] == pdf.pk
        assert payload["sensitive_meta"]["patient_first_name"] == "Anna"
        pdf.refresh_from_db()
        assert (
            self._require_sensitive_meta(pdf.sensitive_meta).patient_first_name
            == "Anna"
        )

    def test_verify_pdf_sensitive_metadata(
        self, client: DjangoClient, pdf: RawPdfFile
    ) -> None:
        response = client.post(
            f"/api/media/pdfs/{pdf.pk}/sensitive-metadata/verify/",
            data={"dob_verified": " YeS ", "names_verified": "0"},
            content_type="application/json",
        )

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["pdf_id"] == pdf.pk
        assert payload["message"] == "Verification state updated successfully"
        assert payload["sensitive_meta"]["dob_verified"] is True
        assert payload["sensitive_meta"]["names_verified"] is False
        assert payload["state_verified"] is False

    def test_get_sensitive_metadata_pk_by_media_type(
        self, client: DjangoClient, video: VideoFile, pdf: RawPdfFile
    ) -> None:
        video_response = client.get(f"/api/media/sensitive-media-id/{video.pk}/video/")
        assert video_response.status_code == 200, video_response.content
        assert video_response.json()["sm"] == video.sensitive_meta_id

        pdf_response = client.get(f"/api/media/sensitive-media-id/{pdf.pk}/pdf/")
        assert pdf_response.status_code == 200, pdf_response.content
        assert pdf_response.json()["sm"] == pdf.sensitive_meta_id
