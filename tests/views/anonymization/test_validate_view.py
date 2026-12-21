"""
Comprehensive unit tests for AnonymizationValidateView.

Tests cover:
- Video file validation endpoint
- report file validation endpoint
- German and ISO date format support
- Error handling and edge cases
- Center name handling
"""

from endoreg_db.services.media.state import update_media_state
import json
import logging
from datetime import date, datetime
from pathlib import Path
from collections.abc import Callable, Mapping
from typing import Any, Literal, Protocol, TypedDict, cast
from unittest.mock import patch
from lx_dtypes.models.contracts.video_text_metadata import VideoTextMetaPayload

import pytest
from django.contrib.auth.models import Group, User
from django.test import Client
from django.core.handlers.wsgi import WSGIRequest
from django.utils import timezone
from django.utils.translation import override
from rest_framework import status
from rest_framework.response import Response as DRFResponse
from rest_framework.test import APIRequestFactory, force_authenticate

from endoreg_db.models.administration.center.center import Center
from endoreg_db.models.administration.person.examiner.examiner import Examiner
from endoreg_db.models.administration.person.user.portal_user_information import (
    PortalUserInfo,
)
from endoreg_db.models.media.anonymization_metrics import (
    AnonymizationFieldMetric,
    AnonymizationMetricField,
    AnonymizationValidationMetric,
)
from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
from endoreg_db.models.other.tag import Tag
from endoreg_db.services.raw_pdf_files import ProcessedReportIntegrityError
from endoreg_db.services.secret_rotation.identity import IdentityReviewRequired
from endoreg_db.services.reports.materialization import DOCUMENT_TYPE_VALUES
from endoreg_db.views.anonymization.validate import AnonymizationValidateView

logger = logging.getLogger(__name__)


class _ErrorResponse(TypedDict):
    error: str


class _MessageResponse(TypedDict):
    message: str


class _ReportFilePayload(TypedDict):
    id: int


class _CaseResolutionPayload(TypedDict):
    status: Literal["linked", "unresolved", "ambiguous"]


class _ValidationContextPayload(TypedDict):
    pseudo_examination_id: str


class _AnonymizationStateFixture(Protocol):
    def mark_anonymization_validated(self) -> None: ...


class _TagManagerFixture(Protocol):
    def values_list(self, field_name: str, *, flat: bool = ...) -> list[str]: ...


class _SensitiveMetaFixture(Protocol):
    patient_first_name: str
    patient_last_name: str
    validation_comment: str | None
    pseudo_examination_id: str
    tags: _TagManagerFixture

    def save(self, *args: object, **kwargs: object) -> None: ...

    def refresh_from_db(self) -> None: ...

    def get_or_create_state(self) -> _AnonymizationStateFixture: ...


class _MediaFileFixture(Protocol):
    id: int
    center: Center
    sensitive_meta: _SensitiveMetaFixture | None
    raw_meta: dict[str, object] | None
    anonymized_text: str | None
    anonym_examination_report_id: int | None
    state_id: int | None

    def refresh_from_db(self) -> None: ...

    def save(self, *args: object, **kwargs: object) -> None: ...

    def get_or_create_state(self) -> _AnonymizationStateFixture: ...


class _PdfValidationSuccessResponse(_MessageResponse):
    anonymized_text_saved: bool
    report_file: _ReportFilePayload
    case_resolution: _CaseResolutionPayload
    validation_context: _ValidationContextPayload


class _AllowedDocumentTypesResponse(_ErrorResponse):
    allowed_document_types: list[str]


_ViewCallable = Callable[..., object]


class _RoleRelation(Protocol):
    def add(self, group: Group) -> None: ...


class _RoleUser(Protocol):
    groups: _RoleRelation


@pytest.mark.django_db
@pytest.mark.parametrize("media_type", ["video", "pdf"])
@pytest.mark.parametrize("membership", ["own", "foreign", "none"])
def test_validation_rechecks_center_scope_on_every_request(
    client: Client, media_type: str, membership: str
) -> None:
    center = Center.objects.create(name="Review Center")
    user = User.objects.create_user(username="scoped-reviewer")
    cast(_RoleUser, user).groups.add(Group.objects.get_or_create(name="data:write")[0])
    info = PortalUserInfo.objects.create(user=user)
    if membership == "own":
        info.centers.add(center)
    elif membership == "foreign":
        info.centers.add(Center.objects.create(name="Unrelated Center"))
    media = (
        VideoFile.objects.create(center=center, raw_video_hash="scope-review")
        if media_type == "video"
        else RawPdfFile.objects.create(center=center, pdf_hash="scope-review")
    )
    if isinstance(media, VideoFile):
        state = media.get_or_create_state()
        update_media_state(state, changes={"processing_error": True})
    client.force_login(user)
    path = f"/api/anonymization/{media.pk}/validate/"
    payload = {
        "file_type": media_type,
        "patient_first_name": "",
        "patient_last_name": "",
        "patient_dob": "1990-01-01",
        "examination_date": "2026-09-01",
        "casenumber": "",
    }
    with patch("endoreg_db.authz.permissions.is_debug_mode", return_value=False):
        response = client.post(path, payload, content_type="application/json")
        if membership == "own":
            # Reaching payload/media validation proves positive scope admission.
            assert response.status_code == (409 if media_type == "video" else 400), (
                response.content
            )
            info.centers.clear()
            response = client.post(path, payload, content_type="application/json")
        assert response.status_code == 404, response.content
    media.refresh_from_db()
    assert media.sensitive_meta is None


@pytest.mark.django_db
def test_validation_rejects_roleless_request(client: Client) -> None:
    center = Center.objects.create(name="Role Review Center")
    user = User.objects.create_user(username="roleless-reviewer")
    PortalUserInfo.objects.create(user=user).centers.add(center)
    video = VideoFile.objects.create(center=center, raw_video_hash="role-review")
    client.force_login(user)
    with patch("endoreg_db.authz.permissions.is_debug_mode", return_value=False):
        response = client.post(
            f"/api/anonymization/{video.pk}/validate/",
            {"file_type": "video"},
            content_type="application/json",
        )
    assert response.status_code == 403
    video.refresh_from_db()
    assert video.sensitive_meta is None


@pytest.mark.django_db
class TestAnonymizationValidateView:
    """Test suite for AnonymizationValidateView."""

    # ------------------------------------------------------------------ #
    # Fixtures                                                           #
    # ------------------------------------------------------------------ #

    @pytest.fixture
    def factory(self) -> APIRequestFactory:
        """Create APIRequestFactory."""
        return APIRequestFactory()

    @pytest.fixture
    def user(self, center: Center) -> User:
        """Create test user."""
        user = User.objects.create_user(username="testuser")
        PortalUserInfo.objects.create(user=user).centers.add(center)
        return user

    @pytest.fixture
    def center(self) -> Center:
        """Create test center."""
        return Center.objects.create(name="Test Center")

    @pytest.fixture
    def video_file(self, center: Center) -> _MediaFileFixture:
        """Create a minimal VideoFile instance for tests."""
        # Adjust fields here if your VideoFile model requires more non-null fields.
        return cast(_MediaFileFixture, VideoFile.objects.create(center=center))

    @pytest.fixture
    def pdf_file(self, center: Center) -> _MediaFileFixture:
        """Create a minimal RawPdfFile instance for tests."""
        # Adjust fields here if your RawPdfFile model requires more non-null fields.
        return cast(_MediaFileFixture, RawPdfFile.objects.create(center=center))

    # ------------------------------------------------------------------ #
    # Helper methods                                                     #
    # ------------------------------------------------------------------ #

    def _validate_view(self) -> _ViewCallable:
        return cast(_ViewCallable, AnonymizationValidateView.as_view())

    def _seed_validated_pdf_identity(
        self, pdf: _MediaFileFixture, payload: Mapping[str, object]
    ) -> None:
        # A mocked successful validator must supply its real persistence contract.
        # Missing clinical data no longer creates placeholder patient/exam links.
        pdf.sensitive_meta = cast(
            _SensitiveMetaFixture,
            SensitiveMeta.create_from_dict({**payload, "center": pdf.center}),
        )
        pdf.save(update_fields=["sensitive_meta"])

    def _post_request(
        self, factory: APIRequestFactory, path: str, data: Mapping[str, object]
    ) -> WSGIRequest:
        request_data: dict[str, object] = {key: value for key, value in data.items()}
        return cast(
            WSGIRequest,
            factory.post(
                path,
                data=json.dumps(request_data),
                content_type="application/json",
            ),
        )

    def _call_view(
        self, view: _ViewCallable, request: WSGIRequest, *, file_id: int
    ) -> DRFResponse:
        """Call a DRF view and return the Response."""
        response = view(request, file_id=file_id)
        assert isinstance(response, DRFResponse)
        return response

    def _force_authenticate(self, request: WSGIRequest, user: User) -> None:
        """Authenticate an APIRequestFactory request.

        DRF accepts the Django request object returned by APIRequestFactory at
        runtime, but the typing stub for force_authenticate is narrower.
        """
        force_authenticate(cast(Any, request), user=user)

    def _response_data(self, response: DRFResponse) -> Mapping[str, object]:
        """Return data as a dict."""
        assert hasattr(response, "data")
        data = json.loads(response.content)
        assert isinstance(data, dict)
        return cast(Mapping[str, object], data)

    def _payload_text(self, payload: Mapping[str, object], key: str) -> str:
        """Extract a text value from payload, flattening lists if necessary."""
        value: object = payload.get(key, "")
        if isinstance(value, list):
            values = cast(list[object], value)
            return " ".join(str(v) for v in values)
        return str(value)

    # ------------------------------------------------------------------ #
    # Tests                                                              #
    # ------------------------------------------------------------------ #

    def test_validate_video_success(
        self, factory: APIRequestFactory, user: User, video_file: _MediaFileFixture
    ) -> None:
        """Test successful video validation with ISO dates."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "1994-03-21",  # ISO format
            "examination_date": "2024-02-15",  # ISO format
            "casenumber": "12345",
            "is_verified": True,
            "file_type": "video",
        }

        request = self._post_request(
            factory,
            f"/api/anonymization/{video_file.id}/validate/",
            data,
        )
        self._force_authenticate(request, user)

        response = self._call_view(
            self._validate_view(), request, file_id=video_file.id
        )

        assert response.status_code == status.HTTP_200_OK
        state = VideoFile.objects.get(pk=video_file.id).state
        assert state is not None
        assert state.anonymization_validated
        assert not state.anonymized

    def test_validate_video_records_derived_metrics_without_patient_values(
        self, factory: APIRequestFactory, user: User, video_file: _MediaFileFixture
    ) -> None:
        sensitive_meta = cast(
            _SensitiveMetaFixture,
            SensitiveMeta.objects.create(
                center=video_file.center,
                patient_first_name="MetricFirst",
                patient_last_name="MetricBeforeSurname",
                patient_dob=timezone.make_aware(datetime(1994, 3, 21)),
                examination_date=date(2024, 2, 15),
                casenumber="CASE-BEFORE",
            ),
        )
        video_file.sensitive_meta = sensitive_meta
        video_file.save(update_fields=["sensitive_meta"])
        data = {
            "patient_first_name": "MetricFirst",
            "patient_last_name": "MetricAfterSurname",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "CASE-AFTER",
            "file_type": "video",
            "no_more_names_confirmed": True,
        }

        with patch.object(VideoFile, "validate_metadata_annotation", return_value=True):
            request = self._post_request(
                factory,
                f"/api/anonymization/{video_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=video_file.id
            )

        assert response.status_code == status.HTTP_200_OK
        metric = AnonymizationValidationMetric.objects.get(video=video_file)
        assert metric.media_type == "video"
        assert metric.no_more_names_confirmed is True
        assert metric.total_fields == len(AnonymizationMetricField.values)
        assert metric.changed_fields >= 2

        last_name_metric = AnonymizationFieldMetric.objects.get(
            validation_metric=metric,
            field_name=AnonymizationMetricField.PATIENT_LAST_NAME,
        )
        assert last_name_metric.present_before is True
        assert last_name_metric.present_after is True
        assert last_name_metric.changed is True
        assert last_name_metric.exact_match is False

        first_name_metric = AnonymizationFieldMetric.objects.get(
            validation_metric=metric,
            field_name=AnonymizationMetricField.PATIENT_FIRST_NAME,
        )
        assert first_name_metric.exact_match is True

        persisted_text = str(metric.__dict__) + str(
            cast(
                list[dict[str, object]],
                list(
                    AnonymizationFieldMetric.objects.filter(
                        validation_metric=metric
                    ).values()
                ),
            )
        )
        assert "MetricBeforeSurname" not in persisted_text
        assert "MetricAfterSurname" not in persisted_text
        assert "CASE-BEFORE" not in persisted_text
        assert "CASE-AFTER" not in persisted_text

    def test_validate_video_failure(
        self, factory: APIRequestFactory, user: User, video_file: _MediaFileFixture
    ) -> None:
        """Test video validation failure."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "file_type": "video",
        }

        with patch.object(
            VideoFile, "validate_metadata_annotation", return_value=False
        ):
            request = self._post_request(
                factory,
                f"/api/anonymization/{video_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=video_file.id
            )
            payload = self._response_data(response)
            error_text = self._payload_text(payload, "error")

            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert "Video validation failed" in error_text

    @pytest.mark.parametrize("media_type", ["pdf", "video"])
    def test_identity_conflict_rolls_back(
        self,
        factory: APIRequestFactory,
        user: User,
        media_type: str,
        video_file: _MediaFileFixture,
        pdf_file: _MediaFileFixture,
    ) -> None:
        media = pdf_file if media_type == "pdf" else video_file
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "",
            "file_type": media_type,
            "document_type": "report_final",
        }

        def conflict(*args: object, **kwargs: object) -> None:
            Center.objects.create(name="Rolled back")
            raise IdentityReviewRequired("private evidence")

        target = (
            patch(
                "endoreg_db.views.anonymization.validate.validate_report_metadata_annotation",
                side_effect=conflict,
            )
            if media_type == "pdf"
            else patch.object(
                VideoFile, "validate_metadata_annotation", side_effect=conflict
            )
        )
        with target:
            request = self._post_request(
                factory, f"/api/anonymization/{media.id}/validate/", data
            )
            self._force_authenticate(request, user)
            response = self._call_view(self._validate_view(), request, file_id=media.id)
        assert response.status_code == status.HTTP_409_CONFLICT
        assert self._response_data(response)["error_code"] == "identity_review_required"
        assert "private evidence" not in str(response.data)
        assert not Center.objects.filter(name="Rolled back").exists()

    def test_pdf_examiner_conflict_preserves_identity(
        self,
        factory: APIRequestFactory,
        user: User,
        center: Center,
        pdf_file: _MediaFileFixture,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from tests.conftest import gen_salt_pair
        from tests.services.test_secret_rotation import write_ring

        _, salt = gen_salt_pair()
        ring = write_ring(tmp_path, salt, (), kind="identity")
        monkeypatch.setenv("DJANGO_IDENTITY_SALT_KEYRING_FILE", str(ring))
        # The hash trims names, but enrollment fingerprints preserve exact input.
        examiner, _ = Examiner.custom_get_or_create("Ada ", "Lovelace", center)
        evidence = (
            examiner.hash,
            examiner.identity_fingerprint,
            examiner.identity_salt_fingerprint,
        )
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "",
            "file_type": "pdf",
            "document_type": "report_final",
        }
        self._seed_validated_pdf_identity(pdf_file, data)
        meta = pdf_file.sensitive_meta
        assert isinstance(meta, SensitiveMeta)
        # Approval reads examiner names from the imported metadata, not the request.
        SensitiveMeta.objects.filter(pk=meta.pk).update(
            examiner_first_name="Ada", examiner_last_name="Lovelace"
        )
        patient_id = meta.pseudo_patient_id
        links = list(meta.examiners.all())
        request = self._post_request(
            factory,
            f"/api/anonymization/{pdf_file.id}/validate/",
            data,
        )
        self._force_authenticate(request, user)
        response = self._call_view(self._validate_view(), request, file_id=pdf_file.id)
        assert response.status_code == status.HTTP_409_CONFLICT, response.data
        assert response.data["error_code"] == "examiner_identity_review_required"
        assert "administrator" in response.data["error"]
        assert "Lovelace" not in str(response.data)
        examiner.refresh_from_db()
        assert (
            examiner.hash,
            examiner.identity_fingerprint,
            examiner.identity_salt_fingerprint,
        ) == evidence
        meta.refresh_from_db()
        assert meta.pseudo_patient_id == patient_id is not None
        assert list(meta.examiners.all()) == links
        pdf_file.refresh_from_db()
        assert pdf_file.state_id is None

    def test_validate_pdf_rejects_unusable_transfer_artifact(
        self, factory: APIRequestFactory, user: User, pdf_file: _MediaFileFixture
    ) -> None:
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "patient_gender": "männlich",
            "casenumber": "",
            "examination_date": "15.02.2024",
            "file_type": "pdf",
            "document_type": "report_final",
        }
        with patch(
            "endoreg_db.views.anonymization.validate.validate_report_metadata_annotation",
            side_effect=ProcessedReportIntegrityError("missing artifact"),
        ) as validate:
            request = self._post_request(
                factory, f"/api/anonymization/{pdf_file.id}/validate/", data
            )
            self._force_authenticate(request, user)
            response = self._call_view(
                self._validate_view(), request, file_id=pdf_file.id
            )
            response_payload = cast(Mapping[str, object], response.data)
            assert response.status_code == status.HTTP_409_CONFLICT, response_payload
            assert (
                response_payload["error_code"]
                == "processed_report_artifact_unavailable"
            )
            assert validate.call_args.kwargs["enforce_processed_artifact"] is True

    @pytest.mark.parametrize("document_type", DOCUMENT_TYPE_VALUES)
    def test_validate_pdf_with_german_dates(
        self,
        factory: APIRequestFactory,
        user: User,
        pdf_file: _MediaFileFixture,
        document_type: str,
    ) -> None:
        """Test validating report with German date format."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "patient_gender": "männlich",
            "casenumber": "12345",
            "anonymized_text": "Anonymized report content",
            "file_type": "pdf",
            "document_type": document_type,
        }

        report_state = RawPdfFile.objects.get(pk=pdf_file.id).get_or_create_state()
        self._seed_validated_pdf_identity(pdf_file, data)
        with patch(
            "endoreg_db.views.anonymization.validate.validate_report_metadata_annotation",
            return_value=True,
        ):
            request = self._post_request(
                factory,
                f"/api/anonymization/{pdf_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=pdf_file.id
            )
            payload = cast(_PdfValidationSuccessResponse, self._response_data(response))
            message = self._payload_text(payload, "message")

            assert response.status_code == status.HTTP_200_OK
            assert "report validated" in message
            pdf_file.refresh_from_db()
            report_state.refresh_from_db()
            assert report_state.anonymized
            assert pdf_file.anonymized_text == "Anonymized report content"
            assert pdf_file.anonym_examination_report_id is not None
            assert isinstance(pdf_file.raw_meta, dict)
            assert pdf_file.raw_meta["document_type"] == document_type
            sensitive_meta = pdf_file.sensitive_meta
            assert sensitive_meta is not None
            assert (
                pdf_file.raw_meta["pseudo_examination_id"]
                == sensitive_meta.pseudo_examination_id
            )
            assert payload["anonymized_text_saved"] is True
            assert payload["report_file"]["id"] == pdf_file.anonym_examination_report_id
            assert payload["case_resolution"]["status"] == "linked"
            assert (
                payload["validation_context"]["pseudo_examination_id"]
                == sensitive_meta.pseudo_examination_id
            )
            metric = AnonymizationValidationMetric.objects.get(pdf=pdf_file)
            assert metric.media_type == "pdf"
            assert metric.document_type == document_type
            assert metric.total_fields == len(AnonymizationMetricField.values)
            assert AnonymizationFieldMetric.objects.filter(
                validation_metric=metric,
                field_name=AnonymizationMetricField.DOCUMENT_TYPE,
                present_after=True,
            ).exists()

    def test_validate_pdf_persists_report_materialization_metadata_in_mocked_validator_path(
        self, factory: APIRequestFactory, user: User, pdf_file: _MediaFileFixture
    ) -> None:
        """
        Regression test:
        Even in the mocked validator path, pdf validation should persist report
        materialization and return structured case-resolution metadata.
        """
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "patient_gender": "männlich",
            "casenumber": "12345",
            "anonymized_text": "Validated text without explicit case linkage",
            "file_type": "pdf",
            "document_type": "report_final",
        }

        self._seed_validated_pdf_identity(pdf_file, data)
        with patch(
            "endoreg_db.views.anonymization.validate.validate_report_metadata_annotation",
            return_value=True,
        ):
            request = self._post_request(
                factory,
                f"/api/anonymization/{pdf_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=pdf_file.id
            )

            assert response.status_code == status.HTTP_200_OK

        pdf_file.refresh_from_db()
        assert pdf_file.anonym_examination_report_id is not None
        response_payload = cast(
            _PdfValidationSuccessResponse, self._response_data(response)
        )
        assert response_payload["case_resolution"]["status"] in {
            "linked",
            "unresolved",
            "ambiguous",
        }

    def test_validate_pdf_failure(
        self, factory: APIRequestFactory, user: User, pdf_file: _MediaFileFixture
    ) -> None:
        """Test report validation failure."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "file_type": "pdf",
            "document_type": "report_final",
        }

        with patch(
            "endoreg_db.views.anonymization.validate.validate_report_metadata_annotation",
            return_value=False,
        ):
            request = self._post_request(
                factory,
                f"/api/anonymization/{pdf_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=pdf_file.id
            )
            payload = self._response_data(response)
            error_text = self._payload_text(payload, "error")

            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert "report validation failed" in error_text

    def test_validate_pdf_requires_document_type(
        self, factory: APIRequestFactory, user: User, pdf_file: _MediaFileFixture
    ) -> None:
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "anonymized_text": "Anonymized report content",
            "file_type": "pdf",
        }

        with patch(
            "endoreg_db.views.anonymization.validate.validate_report_metadata_annotation",
            return_value=True,
        ) as validate_mock:
            request = self._post_request(
                factory,
                f"/api/anonymization/{pdf_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=pdf_file.id
            )
            payload = cast(_AllowedDocumentTypesResponse, self._response_data(response))

            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert "document_type is required" in self._payload_text(payload, "error")
            assert payload["allowed_document_types"]
            validate_mock.assert_not_called()

    def test_validate_pdf_missing_document_type_does_not_mutate_metadata(
        self, factory: APIRequestFactory, user: User, pdf_file: _MediaFileFixture
    ) -> None:
        sensitive_meta = cast(
            _SensitiveMetaFixture,
            SensitiveMeta.objects.create(
                center=pdf_file.center,
                patient_first_name="Original",
                patient_last_name="Person",
                validation_comment="keep",
            ),
        )
        pdf_file.sensitive_meta = sensitive_meta
        pdf_file.raw_meta = {"existing": "value"}
        pdf_file.anonymized_text = "Original text"
        pdf_file.save(update_fields=["sensitive_meta", "raw_meta", "anonymized_text"])

        def mutate_if_called(
            instance: _MediaFileFixture, _payload: Mapping[str, object]
        ) -> bool:
            sensitive_meta = instance.sensitive_meta
            assert sensitive_meta is not None
            sensitive_meta.patient_first_name = "Mutated"
            sensitive_meta.validation_comment = "mutated"
            sensitive_meta.save(
                update_fields=["patient_first_name", "validation_comment"]
            )
            sensitive_meta.get_or_create_state()
            instance.raw_meta = {"document_type": "report_final"}
            instance.anonymized_text = "Mutated text"
            instance.save(update_fields=["raw_meta", "anonymized_text"])
            instance.get_or_create_state().mark_anonymization_validated()
            return True

        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "anonymized_text": "Anonymized report content",
            "file_type": "pdf",
        }

        with patch(
            "endoreg_db.views.anonymization.validate.validate_report_metadata_annotation",
            side_effect=mutate_if_called,
        ) as validate_mock:
            request = self._post_request(
                factory,
                f"/api/anonymization/{pdf_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=pdf_file.id
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        validate_mock.assert_not_called()
        sensitive_meta.refresh_from_db()
        pdf_file.refresh_from_db()
        assert sensitive_meta.patient_first_name == "Original"
        assert sensitive_meta.validation_comment == "keep"
        assert pdf_file.raw_meta == {"existing": "value"}
        assert pdf_file.anonymized_text == "Original text"
        assert pdf_file.state_id is None

    def test_validate_pdf_failure_rolls_back_metadata_mutations(
        self, factory: APIRequestFactory, user: User, pdf_file: _MediaFileFixture
    ) -> None:
        sensitive_meta = cast(
            _SensitiveMetaFixture,
            SensitiveMeta.objects.create(
                center=pdf_file.center,
                patient_first_name="Original",
                patient_last_name="Person",
                validation_comment="keep",
            ),
        )
        pdf_file.sensitive_meta = sensitive_meta
        pdf_file.raw_meta = {"existing": "value"}
        pdf_file.anonymized_text = "Original text"
        pdf_file.save(update_fields=["sensitive_meta", "raw_meta", "anonymized_text"])

        def mutate_and_fail(
            instance: _MediaFileFixture,
            _payload: Mapping[str, object],
            *,
            enforce_processed_artifact: bool,
        ) -> bool:
            assert enforce_processed_artifact is True
            sensitive_meta = instance.sensitive_meta
            assert sensitive_meta is not None
            sensitive_meta.patient_first_name = "Mutated"
            sensitive_meta.validation_comment = "mutated"
            sensitive_meta.save(
                update_fields=["patient_first_name", "validation_comment"]
            )
            sensitive_meta.get_or_create_state()
            instance.raw_meta = {"document_type": "report_final"}
            instance.anonymized_text = "Mutated text"
            instance.save(update_fields=["raw_meta", "anonymized_text"])
            instance.get_or_create_state().mark_anonymization_validated()
            return False

        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "anonymized_text": "Anonymized report content",
            "file_type": "pdf",
            "document_type": "report_final",
        }

        with patch(
            "endoreg_db.views.anonymization.validate.validate_report_metadata_annotation",
            side_effect=mutate_and_fail,
        ) as validate_mock:
            request = self._post_request(
                factory,
                f"/api/anonymization/{pdf_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=pdf_file.id
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        validate_mock.assert_called_once()
        sensitive_meta.refresh_from_db()
        pdf_file.refresh_from_db()
        assert sensitive_meta.patient_first_name == "Original"
        assert sensitive_meta.validation_comment == "keep"
        assert pdf_file.raw_meta == {"existing": "value"}
        assert pdf_file.anonymized_text == "Original text"
        assert pdf_file.state_id is None

    @pytest.mark.parametrize(
        "document_type",
        ["unsupported_type", "pathology_draft", "pathology_final", "pathology_addon"],
    )
    def test_validate_pdf_rejects_unsupported_document_type(
        self,
        factory: APIRequestFactory,
        user: User,
        pdf_file: _MediaFileFixture,
        document_type: str,
    ) -> None:
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "anonymized_text": "Anonymized report content",
            "file_type": "pdf",
            "document_type": document_type,
        }

        with override("en"):
            with patch(
                "endoreg_db.views.anonymization.validate.validate_report_metadata_annotation",
                return_value=True,
            ) as validate_mock:
                request = self._post_request(
                    factory,
                    f"/api/anonymization/{pdf_file.id}/validate/",
                    data,
                )
                self._force_authenticate(request, user)

                response = self._call_view(
                    self._validate_view(), request, file_id=pdf_file.id
                )
                payload = self._response_data(response)

                assert response.status_code == status.HTTP_400_BAD_REQUEST
                assert "document_type" in payload
                assert "not a valid choice" in self._payload_text(
                    payload, "document_type"
                )
                validate_mock.assert_not_called()

    def test_validate_video_keeps_is_verified_false(
        self, factory: APIRequestFactory, user: User, video_file: _MediaFileFixture
    ) -> None:
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "patient_gender": "male",
            "is_verified": False,
            "file_type": "video",
        }

        def check_payload(payload: VideoTextMetaPayload) -> bool:
            assert payload.root.get("is_verified") is False
            return True

        with patch.object(
            VideoFile, "validate_metadata_annotation", side_effect=check_payload
        ):
            request = self._post_request(
                factory,
                f"/api/anonymization/{video_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=video_file.id
            )

            assert response.status_code == status.HTTP_200_OK

    @pytest.mark.parametrize("patient_dob", ["21.03.1994", "1994-03-21"])
    @pytest.mark.parametrize(
        ("gender", "expected"),
        [
            ("not-a-gender", None),
            ("unknown", "unknown"),
            ("other", "other"),
            ("divers", "other"),
        ],
    )
    def test_validate_video_injects_center_name_and_normalizes_gender(
        self,
        factory: APIRequestFactory,
        user: User,
        video_file: _MediaFileFixture,
        patient_dob: str,
        gender: str,
        expected: str | None,
    ) -> None:
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": patient_dob,
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "patient_gender": gender,
            "file_type": "video",
        }

        def check_payload(payload: VideoTextMetaPayload) -> bool:
            assert isinstance(payload, VideoTextMetaPayload)
            assert payload.root.get("center_name") == "Test Center"
            assert payload.root["patient_gender"] == expected
            assert payload.to_dict()["patient_dob"] == "1994-03-21"
            assert payload.to_dict()["examination_date"] == "2024-02-15"
            return True

        with patch.object(
            VideoFile, "validate_metadata_annotation", side_effect=check_payload
        ) as validate_metadata:
            request = self._post_request(
                factory,
                f"/api/anonymization/{video_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=video_file.id
            )

            if expected is None:
                assert response.status_code == status.HTTP_400_BAD_REQUEST
                validate_metadata.assert_not_called()
            else:
                assert response.status_code == status.HTTP_200_OK
                validate_metadata.assert_called_once()

    def test_validate_video_persists_tags_and_erases_free_text_comment(
        self, factory: APIRequestFactory, user: User, video_file: _MediaFileFixture
    ) -> None:
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "file_type": "video",
            "tags": ["Nochmal Überprüfen", "Ausgeschlossen", "Nochmal Überprüfen"],
            "validation_comment": "Bitte vor Freigabe nochmal ansehen.",
        }

        with patch.object(VideoFile, "validate_metadata_annotation", return_value=True):
            request = self._post_request(
                factory,
                f"/api/anonymization/{video_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=video_file.id
            )

            assert response.status_code == status.HTTP_200_OK

        video_file.refresh_from_db()
        sensitive_meta = video_file.sensitive_meta
        assert sensitive_meta is not None
        # Free text is erased by the shared direct-identifier policy.
        assert sensitive_meta.validation_comment == ""
        assert set(sensitive_meta.tags.values_list("name", flat=True)) == {
            "Nochmal Überprüfen",
            "Ausgeschlossen",
        }
        assert Tag.objects.filter(name="Nochmal Überprüfen").exists()

    def test_validate_pdf_records_operation_with_expected_metadata(
        self, factory: APIRequestFactory, user: User, pdf_file: _MediaFileFixture
    ) -> None:
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "patient_gender": "männlich",
            "casenumber": "12345",
            "anonymized_text": "Anonymized report content",
            "file_type": "pdf",
            "document_type": "report_final",
        }

        self._seed_validated_pdf_identity(pdf_file, data)
        with (
            patch(
                "endoreg_db.views.anonymization.validate.validate_report_metadata_annotation",
                return_value=True,
            ),
            patch(
                "endoreg_db.views.anonymization.validate.record_operation"
            ) as record_operation_mock,
        ):
            request = self._post_request(
                factory,
                f"/api/anonymization/{pdf_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=pdf_file.id
            )

            assert response.status_code == status.HTTP_200_OK
            record_operation_mock.assert_called_once()
            _, kwargs = record_operation_mock.call_args
            assert kwargs["action"] == "anonymization.validated"
            assert kwargs["resource_type"] == "pdf"
            assert kwargs["resource_id"] == pdf_file.id
            assert kwargs["meta"]["timestamp_source"] == "manual_examination_date"
            assert kwargs["meta"]["examination_date"] == "2024-02-15"

    def test_validate_nonexistent_file(
        self, factory: APIRequestFactory, user: User
    ) -> None:
        """Test validating non-existent file."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "patient_gender": "männlich",
        }

        request = self._post_request(
            factory, "/api/anonymization/99999/validate/", data
        )
        self._force_authenticate(request, user)

        response = self._call_view(self._validate_view(), request, file_id=99999)
        payload = self._response_data(response)
        error_text = self._payload_text(payload, "error")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "not found" in error_text

    def test_validate_invalid_date_format(
        self, factory: APIRequestFactory, user: User, video_file: _MediaFileFixture
    ) -> None:
        """Test validation with invalid date format."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "invalid-date-format",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
        }

        request = self._post_request(
            factory, f"/api/anonymization/{video_file.id}/validate/", data
        )
        self._force_authenticate(request, user)

        response = self._call_view(
            self._validate_view(), request, file_id=video_file.id
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        payload = self._response_data(response)
        invalid_error = payload.get("patient_dob")
        assert invalid_error

    def test_validate_with_is_verified_default(
        self, factory: APIRequestFactory, user: User, video_file: _MediaFileFixture
    ) -> None:
        """Test that is_verified defaults to True."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "patient_gender": "male",
        }

        def check_is_verified(payload: VideoTextMetaPayload) -> bool:
            assert payload.root.get("is_verified") is True
            return True

        with patch.object(
            VideoFile, "validate_metadata_annotation", side_effect=check_is_verified
        ):
            request = self._post_request(
                factory,
                f"/api/anonymization/{video_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=video_file.id
            )

            assert response.status_code == status.HTTP_200_OK

    def test_validate_video_without_file_type_specified(
        self, factory: APIRequestFactory, user: User, video_file: _MediaFileFixture
    ) -> None:
        """Test validation tries video first when file_type not specified."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
        }

        with patch.object(VideoFile, "validate_metadata_annotation", return_value=True):
            request = self._post_request(
                factory,
                f"/api/anonymization/{video_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=video_file.id
            )
            payload = self._response_data(response)
            message = self._payload_text(payload, "message")

            assert response.status_code == status.HTTP_200_OK
            assert "Video validated" in message

    def test_validate_empty_payload(
        self, factory: APIRequestFactory, user: User, video_file: _MediaFileFixture
    ) -> None:
        """Empty payload should be rejected by serializer requirements."""
        data: dict[str, object] = {}

        request = self._post_request(
            factory, f"/api/anonymization/{video_file.id}/validate/", data
        )
        self._force_authenticate(request, user)

        response = self._call_view(
            self._validate_view(), request, file_id=video_file.id
        )
        payload = self._response_data(response)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "patient_first_name" in payload

    def test_validate_with_all_fields(
        self, factory: APIRequestFactory, user: User, video_file: _MediaFileFixture
    ) -> None:
        """Test validation with all possible fields."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "patient_gender": "M",
            "center_name": "Custom Center",
            "is_verified": True,
            "file_type": "video",
        }

        with patch.object(VideoFile, "validate_metadata_annotation", return_value=True):
            request = self._post_request(
                factory,
                f"/api/anonymization/{video_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=video_file.id
            )

            assert response.status_code == status.HTTP_200_OK

    def test_validate_video_type_missing_video_returns_not_found(
        self, factory: APIRequestFactory, user: User
    ) -> None:
        """Explicit video requests should not fall back to reports when video is missing."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "file_type": "video",
        }

        request = self._post_request(factory, "/api/anonymization/9999/validate/", data)
        self._force_authenticate(request, user)

        with patch.object(
            RawPdfFile.objects,
            "filter",
            side_effect=AssertionError("report lookup should not occur"),
        ):
            response = self._call_view(self._validate_view(), request, file_id=9999)
            payload = self._response_data(response)
            error_text = self._payload_text(payload, "error")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "Video 9999 not found" in error_text

    def test_validate_pdf_type_missing_pdf_returns_not_found(
        self, factory: APIRequestFactory, user: User
    ) -> None:
        """Explicit report requests should not fall back to videos when report is missing."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
            "file_type": "pdf",
        }

        request = self._post_request(factory, "/api/anonymization/8888/validate/", data)
        self._force_authenticate(request, user)

        with patch.object(
            VideoFile.objects,
            "filter",
            side_effect=AssertionError("Video lookup should not occur"),
        ):
            response = self._call_view(self._validate_view(), request, file_id=8888)
            payload = self._response_data(response)
            error_text = self._payload_text(payload, "error")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert "report 8888 not found" in error_text

    def test_validate_video_exception_returns_server_error(
        self, factory: APIRequestFactory, user: User, video_file: _MediaFileFixture
    ) -> None:
        """Exceptions during video validation should surface as server errors."""
        data = {
            "patient_first_name": "Max",
            "patient_last_name": "Mustermann",
            "patient_dob": "21.03.1994",
            "examination_date": "15.02.2024",
            "casenumber": "12345",
        }

        with patch.object(
            VideoFile,
            "validate_metadata_annotation",
            side_effect=RuntimeError("boom"),
        ):
            request = self._post_request(
                factory,
                f"/api/anonymization/{video_file.id}/validate/",
                data,
            )
            self._force_authenticate(request, user)

            response = self._call_view(
                self._validate_view(), request, file_id=video_file.id
            )
            payload = self._response_data(response)
            error_text = self._payload_text(payload, "error")

            assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
            assert "unexpected error" in error_text
