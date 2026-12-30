from __future__ import annotations

# pyright: reportUnknownMemberType=false

from typing import cast

import pytest
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import Group, User
from django.core.files.uploadedfile import SimpleUploadedFile, UploadedFile
from django.test import TestCase
from django.test.utils import override_settings

from endoreg_db.models import (
    ApplicationSettings,
    Center,
    Examiner,
    NetworkNode,
    PortalUserInfo,
    RawPdfFile,
    ReportLlmInferenceJob,
    UploadJob,
)

from endoreg_db.views.misc import upload_views

MINIMAL_PDF_BYTES = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"


class UploadEndpointTests(TestCase):
    def test_changed_content_with_same_key_returns_conflict_without_dispatch(self):
        self._authenticate_for_center()
        with patch(
            "endoreg_db.services.hub.ingest.start_upload_job_processing",
            return_value="inline",
        ) as dispatch:
            first = self.client.post(
                "/api/upload/",
                data={
                    "file": SimpleUploadedFile(
                        "first.pdf", MINIMAL_PDF_BYTES, content_type="application/pdf"
                    )
                },
                HTTP_IDEMPOTENCY_KEY="immutable-upload",
            )
            assert first.status_code == 201, first.content
            second = self.client.post(
                "/api/upload/",
                data={
                    "file": SimpleUploadedFile(
                        "changed.pdf",
                        MINIMAL_PDF_BYTES + b"\n% changed",
                        content_type="application/pdf",
                    )
                },
                HTTP_IDEMPOTENCY_KEY="immutable-upload",
            )
        assert second.status_code == 409, second.content
        assert UploadJob.objects.count() == 1
        dispatch.assert_called_once()

    def test_upload_rejects_disguised_content_without_persistence_or_dispatch(self):
        self._authenticate_for_center()
        with (
            patch(
                "endoreg_db.services.hub.ingest.create_or_reuse_upload_job"
            ) as create,
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing"
            ) as dispatch,
        ):
            for suffix in ("pdf", "mp4", "avi", "mov", "wmv"):
                with self.subTest(suffix=suffix):
                    response = self.client.post(
                        "/api/upload/",
                        data={
                            "file": SimpleUploadedFile(
                                f"disguised.{suffix}",
                                b"This is plain text, not a report or video.",
                                content_type="application/pdf",
                            )
                        },
                    )
                    assert response.status_code == 400, response.content
                    assert "file type" in response.json()["error"]
            create.assert_not_called()
            dispatch.assert_not_called()
        assert UploadJob.objects.count() == 0

    def test_detector_failures_reject_before_persistence_or_dispatch(self):
        self._authenticate_for_center()
        cases = (
            (False, None, "unavailable"),
            (True, "", "could not be determined"),
            (True, "application/octet-stream", "could not be determined"),
            (True, RuntimeError("native detector failed"), "detection failed"),
        )
        with (
            patch(
                "endoreg_db.services.hub.ingest.create_or_reuse_upload_job"
            ) as create,
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing"
            ) as dispatch,
        ):
            for available, result, expected_error in cases:
                with (
                    # xdist/execnet can only serialize primitive subTest params.
                    self.subTest(result=repr(result)),
                    patch.object(upload_views, "_mime_detector") as load_detector,
                ):
                    detector = load_detector.return_value
                    if not available:
                        load_detector.return_value = None
                    if isinstance(result, Exception):
                        detector.from_buffer.side_effect = result
                    else:
                        detector.from_buffer.return_value = result
                    response = self.client.post(
                        "/api/upload/",
                        data={
                            "file": SimpleUploadedFile("valid.pdf", MINIMAL_PDF_BYTES)
                        },
                    )
                    assert response.status_code == 400, response.content
                    assert expected_error in response.json()["error"]
            create.assert_not_called()
            dispatch.assert_not_called()
        assert UploadJob.objects.count() == 0

    def test_pdf_content_is_accepted_independent_of_filename_and_declared_type(self):
        self._authenticate_for_center()
        with patch("endoreg_db.services.hub.ingest.start_upload_job_processing"):
            response = self.client.post(
                "/api/upload/",
                data={
                    "file": SimpleUploadedFile(
                        "report.untrusted", MINIMAL_PDF_BYTES, content_type="text/plain"
                    )
                },
            )
        assert response.status_code == 201, response.content
        assert UploadJob.objects.get().content_type == "application/pdf"

    def _authenticate_for_center(self, center: Center | None = None) -> Center:
        resolved_center = center or ApplicationSettings.get_solo().center
        if resolved_center is None:
            resolved_center = Center.objects.create(name=f"upload-{uuid4().hex[:8]}")
            settings_obj = ApplicationSettings.get_solo()
            settings_obj.center = resolved_center
            settings_obj.save(update_fields=["center"])
        user = User.objects.create_user(username=f"upload-user-{uuid4().hex[:8]}")
        user.groups.add(Group.objects.get_or_create(name="patient:write")[0])
        portal_info = PortalUserInfo.objects.create(user=user)
        portal_info.centers.add(resolved_center)
        self.client.force_login(user)
        return resolved_center

    def test_upload_rejects_missing_file(self):
        response = self.client.post("/api/upload/", data={})
        assert response.status_code == 400, response.content
        assert "No file provided" in response.json()["error"]

    def test_upload_rejects_unknown_multipart_fields_before_job_creation(self):
        self._authenticate_for_center()
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        response = self.client.post(
            "/api/upload/",
            data={"file": uploaded, "unexpected": "silently-dropped-before"},
        )

        assert response.status_code == 400, response.content
        assert response.json() == {
            "error": "Unknown upload request field(s): unexpected"
        }
        assert UploadJob.objects.count() == 0

    def test_upload_status_returns_404_for_unknown_job(self):
        response = self.client.get(f"/api/upload/{uuid4()}/status/")
        assert response.status_code == 404, response.content

    def test_upload_pdf_creates_job_and_status_is_available(self):
        self._authenticate_for_center()
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            response = self.client.post("/api/upload/", data={"file": uploaded})

        assert response.status_code == 201, response.content
        payload = response.json()
        assert "upload_id" in payload
        assert "status_url" in payload
        assert payload["status_url"].endswith(f"/upload/{payload['upload_id']}/status/")

        status_response = self.client.get(payload["status_url"])
        assert status_response.status_code == 200, status_response.content
        status_payload = status_response.json()
        assert status_payload["id"] == payload["upload_id"]
        assert status_payload["status"] == "pending"

    def test_upload_reuses_existing_job_for_same_idempotency_key(self):
        self._authenticate_for_center()
        uploaded_a = SimpleUploadedFile(
            name="upload-a.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )
        uploaded_b = SimpleUploadedFile(
            name="upload-b.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            first = self.client.post(
                "/api/upload/",
                data={"file": uploaded_a, "source_system": "site-a"},
                HTTP_IDEMPOTENCY_KEY="same-logical-upload",
            )
            second = self.client.post(
                "/api/upload/",
                data={"file": uploaded_b, "source_system": "site-a"},
                HTTP_IDEMPOTENCY_KEY="same-logical-upload",
            )

        assert first.status_code == 201, first.content
        assert second.status_code == 200, second.content
        assert first.json()["upload_id"] == second.json()["upload_id"]

    def test_upload_reuses_existing_job_for_same_content_hash(self):
        self._authenticate_for_center()
        uploaded_a = SimpleUploadedFile(
            name="upload-a.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )
        uploaded_b = SimpleUploadedFile(
            name="renamed-upload.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            first = self.client.post(
                "/api/upload/",
                data={"file": uploaded_a, "source_system": "site-a"},
            )
            second = self.client.post(
                "/api/upload/",
                data={"file": uploaded_b, "source_system": "site-b"},
            )

        assert first.status_code == 201, first.content
        assert second.status_code == 200, second.content
        assert first.json()["upload_id"] == second.json()["upload_id"]

    def test_upload_rejects_unknown_declared_center(self):
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            response = self.client.post(
                "/api/upload/",
                data={"file": uploaded, "center_key": "missing-center"},
            )

        assert response.status_code == 400, response.content
        assert "Unknown center_key" in response.json()["error"]

    def test_upload_uses_default_center_when_none_declared(self):
        default_center = Center.objects.create(
            name="default-center",
            display_name="Default Center",
        )
        settings_obj = ApplicationSettings.get_solo()
        settings_obj.center = default_center
        settings_obj.save()
        self._authenticate_for_center(default_center)

        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            response = self.client.post("/api/upload/", data={"file": uploaded})

        assert response.status_code == 201, response.content
        upload_job = UploadJob.objects.get(id=response.json()["upload_id"])
        source_center = cast(Center, getattr(upload_job, "source_center"))
        assert source_center == default_center

    @override_settings(ENDOREG_DEPLOYMENT_ROLE="central_hub")
    def test_hub_mode_rejects_unauthenticated_upload(self):
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            response = self.client.post(
                "/api/upload/",
                data={"file": uploaded, "center_key": "any-center"},
            )

        assert response.status_code == 403, response.content
        assert "Authentication is required" in response.json()["error"]

    @override_settings(ENDOREG_DEPLOYMENT_ROLE="central_hub")
    def test_hub_mode_requires_declared_center_key(self):
        user = User.objects.create_user(username="hub-user", password="secret")
        self.client.force_login(user)
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            response = self.client.post(
                "/api/upload/",
                data={"file": uploaded},
            )

        assert response.status_code == 400, response.content
        assert "center_key is required" in response.json()["error"]

    @override_settings(ENDOREG_DEPLOYMENT_ROLE="local_study_server")
    def test_local_study_server_rejects_unauthenticated_upload(self):
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            response = self.client.post(
                "/api/upload/",
                data={"file": uploaded, "center_key": "any-center"},
            )

        assert response.status_code == 403, response.content
        assert "Authentication is required" in response.json()["error"]

    @override_settings(ENDOREG_DEPLOYMENT_ROLE="local_study_server")
    def test_local_study_server_requires_declared_center_key(self):
        user = User.objects.create_user(username="study-user", password="secret")
        self.client.force_login(user)
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            response = self.client.post("/api/upload/", data={"file": uploaded})

        assert response.status_code == 400, response.content
        assert "center_key is required" in response.json()["error"]

    @override_settings(ENDOREG_DEPLOYMENT_ROLE="local_study_server")
    def test_local_study_server_rejects_center_mismatch(self):
        center_a = Center.objects.create(name="study-a", display_name="Study A")
        center_b = Center.objects.create(name="study-b", display_name="Study B")
        user = User.objects.create_user(username="study-user", password="secret")
        examiner = Examiner.objects.create(
            first_name="Study",
            last_name="User",
            hash="study-user-hash",
            center=center_a,
        )
        PortalUserInfo.objects.create(user=user, examiner=examiner)
        self.client.force_login(user)
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            response = self.client.post(
                "/api/upload/",
                data={"file": uploaded, "center_key": center_b.center_key},
            )

        assert response.status_code == 403, response.content
        assert "outside the authenticated scope" in response.json()["error"]

    @override_settings(ENDOREG_DEPLOYMENT_ROLE="local_study_server")
    def test_local_study_server_accepts_authenticated_center_scoped_upload(self):
        center = Center.objects.create(name="study-center", display_name="Study Center")
        user = User.objects.create_user(username="study-user", password="secret")
        examiner = Examiner.objects.create(
            first_name="Study",
            last_name="User",
            hash="study-user-hash",
            center=center,
        )
        PortalUserInfo.objects.create(user=user, examiner=examiner)
        self.client.force_login(user)
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            response = self.client.post(
                "/api/upload/",
                data={"file": uploaded, "center_key": center.center_key},
            )

        assert response.status_code == 201, response.content
        upload_job = UploadJob.objects.get(id=response.json()["upload_id"])
        source_center = cast(Center, getattr(upload_job, "source_center"))
        assert source_center == center

    @override_settings(
        ENDOREG_DEPLOYMENT_ROLE="central_hub",
        ENDOREG_HUB_TRANSFER_REQUIRE_SECURE_TRANSPORT=False,
        ENDOREG_HUB_TRANSFER_REQUIRE_MTLS=False,  # Disable SSL check, but keep logic check
    )
    def test_hub_mode_accepts_authenticated_upload_with_center_key(self):
        # 1. Setup the Center and User
        center = Center.objects.create(name="hub-center", display_name="Hub Center")
        user = User.objects.create_user(username="hub-user", password="secret")

        examiner = Examiner.objects.create(
            first_name="Hub", last_name="User", hash="hub-user-hash", center=center
        )
        PortalUserInfo.objects.create(user=user, examiner=examiner)

        # 2. Setup the Machine (The NetworkNode)
        node = NetworkNode.objects.create(node_key="test-node-123", is_active=True)
        node.set_shared_secret("super-secret-key")
        node.save()

        self.client.force_login(user)
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            # 3. Pass the Node Headers. This satisfies _enforce_transfer_node_auth
            response = self.client.post(
                "/api/upload/",
                data={
                    "file": uploaded,
                    "center_key": center.center_key,
                },
                HTTP_X_NETWORK_NODE_KEY=node.node_key,
                HTTP_X_NETWORK_NODE_SECRET="super-secret-key",
            )

        assert response.status_code == 201, response.content

    @override_settings(ENDOREG_DEPLOYMENT_ROLE="central_hub")
    def test_hub_mode_rejects_authenticated_upload_without_center_scope(self):
        center = Center.objects.create(name="hub-center", display_name="Hub Center")
        user = User.objects.create_user(
            username="unscoped-hub-user",
            password="secret",
        )
        self.client.force_login(user)
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ),
        ):
            response = self.client.post(
                "/api/upload/",
                data={"file": uploaded, "center_key": center.center_key},
            )

        assert response.status_code == 403, response.content
        assert "do not have access" in response.json()["error"]

    def test_upload_status_is_center_scoped_for_authenticated_users(self):
        center_a = Center.objects.create(name="center-a", display_name="Center A")
        center_b = Center.objects.create(name="center-b", display_name="Center B")

        examiner = Examiner.objects.create(
            first_name="Scoped",
            last_name="User",
            hash="scoped-user-hash",
            center=center_b,
        )
        user = User.objects.create_user(username="scoped-user", password="secret")
        PortalUserInfo.objects.create(user=user, examiner=examiner)

        upload_job = UploadJob.objects.create(
            file=SimpleUploadedFile(
                name="status-scope.pdf",
                content=MINIMAL_PDF_BYTES,
                content_type="application/pdf",
            ),
            content_type="application/pdf",
            source_center=center_a,
            source_system="site-a",
        )

        self.client.force_login(user)
        response = self.client.get(f"/api/upload/{upload_job.id}/status/")
        assert response.status_code == 404, response.content

    def test_upload_status_includes_report_llm_job_for_queued_import(self):
        center = Center.objects.create(name="llm-status-center")
        self._authenticate_for_center(center)
        upload_job = UploadJob.objects.create(
            file=SimpleUploadedFile(
                name="status-report.pdf",
                content=MINIMAL_PDF_BYTES,
                content_type="application/pdf",
            ),
            content_type="application/pdf",
            source_center=center,
            source_system="api",
            ingest_mode=UploadJob.IngestMode.API,
        )
        job = ReportLlmInferenceJob.objects.create(
            upload_job=upload_job,
            operation=ReportLlmInferenceJob.OPERATION_IMPORT,
            status=ReportLlmInferenceJob.STATUS_QUEUED,
            task_id="status-task",
            queue="llm_inference",
            config={"kind": "report_llm_import", "queue": "llm_inference"},
            result={},
        )

        response = self.client.get(f"/api/upload/{upload_job.id}/status/")

        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["report_llm_job"]["status"] == "queued"
        assert payload["report_llm_job"]["operation"] == "report_llm_import"
        assert payload["report_llm_job"]["job_id"] == job.job_key
        assert payload["report_llm_job"]["task_id"] == "status-task"
        assert payload["report_llm_job"]["queue"] == "llm_inference"
        assert payload["report_llm_job"]["result"] == {}
        assert "report_id" not in payload["report_llm_job"]
        assert "poll_url" not in payload["report_llm_job"]

    def test_upload_status_report_llm_job_includes_poll_url_after_pdf_exists(self):
        center = Center.objects.create(name="llm-status-completed-center")
        self._authenticate_for_center(center)
        report = RawPdfFile.objects.create(
            center=center,
            pdf_hash=f"llm-status-completed-report-{uuid4().hex}",
            file=SimpleUploadedFile(
                name="status-report-completed.pdf",
                content=MINIMAL_PDF_BYTES,
                content_type="application/pdf",
            ),
        )
        upload_job = UploadJob.objects.create(
            file=SimpleUploadedFile(
                name="status-report-completed-upload.pdf",
                content=MINIMAL_PDF_BYTES,
                content_type="application/pdf",
            ),
            content_type="application/pdf",
            source_center=center,
            source_system="api",
            ingest_mode=UploadJob.IngestMode.API,
        )
        job = ReportLlmInferenceJob.objects.create(
            upload_job=upload_job,
            pdf=report,
            operation=ReportLlmInferenceJob.OPERATION_IMPORT,
            status=ReportLlmInferenceJob.STATUS_SUCCESS,
            task_id="status-completed-task",
            queue="llm_inference",
            config={"kind": "report_llm_import", "queue": "llm_inference"},
            result={"pdf_id": report.pk},
        )

        response = self.client.get(f"/api/upload/{upload_job.id}/status/")

        assert response.status_code == 200, response.content
        report_job = response.json()["report_llm_job"]
        assert report_job["report_id"] == report.pk
        assert report_job["poll_url"] == (
            f"/endoreg-api/media/pdfs/{report.pk}/llm-jobs/{job.job_key}/"
        )

    def test_upload_dispatches_inline_processing_when_celery_is_unavailable(self):
        self._authenticate_for_center()
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                return_value="inline",
            ) as start_processing,
        ):
            response = self.client.post("/api/upload/", data={"file": uploaded})

        assert response.status_code == 201, response.content
        upload_job = UploadJob.objects.get(id=response.json()["upload_id"])
        assert upload_job.storage_class == UploadJob.StorageClass.INGEST
        assert upload_job.storage_tier == UploadJob.StorageTier.UPLOAD_API
        assert upload_job.retention_policy == UploadJob.RetentionPolicy.PRESERVE_SOURCE
        assert upload_job.cleanup_status == UploadJob.CleanupStatus.PENDING
        start_processing.assert_called_once_with(upload_job=upload_job)

    def test_upload_returns_500_when_processing_handoff_fails(self):
        self._authenticate_for_center()
        uploaded = SimpleUploadedFile(
            name="upload-test.pdf",
            content=MINIMAL_PDF_BYTES,
            content_type="application/pdf",
        )

        with (
            patch("endoreg_db.views.misc.upload_views.CELERY_AVAILABLE", False),
            patch(
                "endoreg_db.services.hub.ingest.start_upload_job_processing",
                side_effect=RuntimeError("inline processing failed"),
            ),
        ):
            response = self.client.post("/api/upload/", data={"file": uploaded})

        assert response.status_code == 500, response.content
        assert (
            "Failed to start processing: inline processing failed"
            in response.json()["error"]
        )


class _MimeTestView(upload_views.UploadFileView):
    def detect_mime_type(self, uploaded_file: UploadedFile[bytes]) -> str:
        return self._detect_mime_type(uploaded_file)


@pytest.mark.no_db
@pytest.mark.parametrize(
    "mime_type", sorted(upload_views.UploadFileView.ALLOWED_MIME_TYPES)
)
def test_mime_detection_reads_content_from_start_and_rewinds(mime_type: str) -> None:
    uploaded = SimpleUploadedFile(
        "misleading.bin", MINIMAL_PDF_BYTES, content_type="text/plain"
    )
    uploaded.seek(10)
    with patch.object(upload_views, "_mime_detector") as load_detector:
        detector = load_detector.return_value
        detector.from_buffer.return_value = mime_type
        assert _MimeTestView().detect_mime_type(uploaded) == mime_type
        detector.from_buffer.assert_called_once_with(MINIMAL_PDF_BYTES, mime=True)
    assert uploaded.tell() == 0


@pytest.mark.no_db
@pytest.mark.parametrize(
    "failure", [None, "", "application/octet-stream", RuntimeError("failure")]
)
def test_mime_detection_rewinds_after_rejection(
    failure: str | Exception | None,
) -> None:
    uploaded = SimpleUploadedFile("disguised.pdf", MINIMAL_PDF_BYTES)
    uploaded.seek(10)
    with patch.object(upload_views, "_mime_detector") as load_detector:
        detector = load_detector.return_value
        if failure is None:
            load_detector.return_value = None
        if isinstance(failure, Exception):
            detector.from_buffer.side_effect = failure
        else:
            detector.from_buffer.return_value = failure
        with pytest.raises(ValueError):
            _MimeTestView().detect_mime_type(uploaded)
    assert uploaded.tell() == 0
