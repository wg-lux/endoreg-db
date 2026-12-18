from __future__ import annotations

from tests.helpers.default_objects import media_client
from tests.helpers.media_states import create_media_state


from datetime import timedelta
from uuid import uuid4
from pathlib import Path

import pytest
from django.test import TestCase
from django.utils import timezone
from endoreg_db.models.state.video import VideoState
from endoreg_db.models.state.raw_pdf import RawPdfState
from django.core.files.base import ContentFile

from endoreg_db.models import Center, RawPdfFile, UploadJob, VideoFile
from endoreg_db.services.media.operation_gate import create_video_stream_lease
from endoreg_db.utils.file_operations import atomic_write_file
from endoreg_db.utils.hashs import get_file_hash
from endoreg_db.utils.paths import get_runtime_paths


class MediaManagementEndpointTests(TestCase):
    def setUp(self):
        suffix = uuid4().hex[:8]
        self.center = Center.objects.create(name=f"mm-center-{suffix}")
        self.client = media_client(self.center)
        self.video = VideoFile.objects.create(
            center=self.center,
            raw_video_hash=f"mm-video-{uuid4().hex}",
            original_file_name="mm-video.mp4",
        )

    def test_force_removal_requires_explicit_maintenance_and_center(self):
        pdf = RawPdfFile.objects.create(center=self.center, pdf_hash=uuid4().hex)
        foreign = Center.objects.create(name="foreign")
        for client, expected in (
            (media_client(None, None), 403),
            (media_client(self.center, None), 403),
            (media_client(self.center, "maintenance:read"), 403),
            (media_client(self.center, "data:write"), 403),
            (media_client(foreign), 404),
            (media_client(None), 404),
        ):
            for kind, pk in (("pdf", pdf.pk), ("video", self.video.pk)):
                for path in (
                    f"force-remove/{kind}/{pk}/",
                    f"cleanup/?force=true&type=all&file_type={kind}&file_id={pk}",
                ):
                    response = client.delete(f"/api/media-management/{path}")
                    assert response.status_code == expected, response.content
        pdf.refresh_from_db()
        self.video.refresh_from_db()

    def test_bulk_cleanup_excludes_foreign_media(self):
        foreign = media_client(Center.objects.create(name="foreign"))
        response = foreign.delete(
            "/api/media-management/cleanup/?force=true&type=unfinished"
        )
        assert response.status_code == 200
        assert response.json()["removed_items"] == []
        self.video.refresh_from_db()

    def test_media_management_status_endpoint(self):
        response = self.client.get("/api/media-management/status/")
        assert response.status_code == 200, response.content
        payload = response.json()
        assert "videos" in payload
        assert "pdfs" in payload
        assert "cleanup_opportunities" in payload
        assert "total_files" in payload

    def test_media_management_cleanup_dry_run_endpoint(self):
        response = self.client.delete(
            "/api/media-management/cleanup/?type=unfinished&force=false"
        )
        assert response.status_code == 200, response.content
        payload = response.json()
        assert "summary" in payload
        assert payload["summary"]["dry_run"] is True

    def test_scoped_cleanup_previews_then_removes_only_the_selected_video(self):
        other_video = VideoFile.objects.create(
            center=self.center, raw_video_hash=f"mm-video-{uuid4().hex}"
        )
        video_id = self.video.pk
        pdf = RawPdfFile.objects.create(
            pk=video_id, center=self.center, pdf_hash=uuid4().hex
        )
        endpoint = f"/api/media-management/cleanup/?type=all&file_type=video&file_id={video_id}"

        for force in (False, True):
            response = self.client.delete(f"{endpoint}&force={str(force).lower()}")
            assert response.status_code == 200, response.content
            payload = response.json()
            assert [
                (item["type"], item["id"]) for item in payload["removed_items"]
            ] == [("video", video_id)]
            assert payload["summary"]["dry_run"] is not force
            assert payload["summary"]["total_removed"] == 1
            assert VideoFile.objects.filter(pk=video_id).exists() is not force
            assert VideoFile.objects.filter(pk=other_video.pk).exists()
            assert RawPdfFile.objects.filter(pk=pdf.pk).exists()

    def test_invalid_scoped_cleanup_does_not_fall_through_to_bulk_deletion(self):
        endpoint = "/api/media-management/cleanup/?force=true&type=all"
        for scope in (
            f"file_id={self.video.pk}",
            "file_type=video&file_id=",
            "file_type=video&file_id=0",
            "file_type=pdf",
        ):
            response = self.client.delete(f"{endpoint}&{scope}")
            assert response.status_code == 400, response.content
            assert VideoFile.objects.filter(pk=self.video.pk).exists()

    def test_stale_cleanup_preserves_busy_video_and_commits_prior_removal(self):
        busy_video = VideoFile.objects.create(
            center=self.center, raw_video_hash=f"mm-video-{uuid4().hex}"
        )
        stale_at = timezone.now() - timedelta(hours=3)
        for video in (self.video, busy_video):
            video.state = create_media_state(VideoState, frames_extracted=True)
            video.uploaded_at = stale_at
            video.save(update_fields=["state", "uploaded_at"])
        assert create_video_stream_lease(busy_video, file_type="processed") is not None
        removable_id = self.video.pk

        response = self.client.delete(
            "/api/media-management/cleanup/?type=stale&force=true"
        )

        assert response.status_code == 409, response.content
        assert not VideoFile.objects.filter(pk=removable_id).exists()
        assert VideoFile.objects.filter(pk=busy_video.pk).exists()

    def test_media_management_force_remove_missing_file(self):
        response = self.client.delete(
            "/api/media-management/force-remove/video/999999/"
        )
        assert response.status_code == 404, response.content
        assert response.json()["detail"] == "File not found"

    def test_untyped_and_invalid_deletion_preserve_both_media(self):
        pdf = RawPdfFile.objects.create(
            pk=self.video.pk, center=self.center, pdf_hash=uuid4().hex
        )
        for prefix in ("", "unknown/", "all/"):
            response = self.client.delete(
                f"/api/media-management/force-remove/{prefix}{self.video.pk}/"
            )
            assert response.status_code == 400, response.content
            assert VideoFile.objects.filter(pk=self.video.pk).exists()
            assert RawPdfFile.objects.filter(pk=pdf.pk).exists()

    def test_typed_deletion_preserves_other_type_and_job_history(self):
        pdf = RawPdfFile.objects.create(
            pk=self.video.pk, center=self.center, pdf_hash=uuid4().hex
        )
        media_id = self.video.pk
        video_hash = self.video.raw_video_hash
        job = UploadJob.objects.create(
            source_center=self.center, content_type="video/mp4", content_hash=video_hash
        )
        previous_job = UploadJob.objects.create(
            source_center=self.center,
            content_type="video/mp4",
            content_hash=video_hash,
            status=UploadJob.Status.ERROR,
            error_code=UploadJob.ErrorCode.PROCESSING_FAILED,
        )
        response = self.client.delete(
            f"/api/media-management/force-remove/pdf/{media_id}/"
        )
        assert response.status_code == 200, response.content
        assert response.json()["file_type"] == "pdf"
        assert not RawPdfFile.objects.filter(pk=pdf.pk).exists()
        assert VideoFile.objects.filter(pk=media_id).exists()
        job.refresh_from_db()
        assert job.status == UploadJob.Status.PENDING
        # A missing PDF must never fall through to the video with the same ID.
        response = self.client.delete(
            f"/api/media-management/force-remove/pdf/{media_id}/"
        )
        assert response.status_code == 404, response.content
        assert VideoFile.objects.filter(pk=media_id).exists()
        response = self.client.delete(
            f"/api/media-management/force-remove/video/{media_id}/"
        )
        assert response.status_code == 409, response.content
        assert VideoFile.objects.filter(pk=media_id).exists()
        job.refresh_from_db()
        assert job.status == UploadJob.Status.PENDING

        # Explicit deletion may proceed only once the import is terminal.
        job.status = UploadJob.Status.ANONYMIZED
        job.save(update_fields=["status", "updated_at"])
        response = self.client.delete(
            f"/api/media-management/force-remove/video/{media_id}/"
        )
        assert response.status_code == 200, response.content
        assert response.json()["file_type"] == "video"
        assert not VideoFile.objects.filter(pk=media_id).exists()
        job.refresh_from_db()
        previous_job.refresh_from_db()
        assert job.status == UploadJob.Status.LOST
        assert job.error_code == UploadJob.ErrorCode.MEDIA_INTEGRITY_FAILED
        assert (
            job.processing_provenance["media_integrity_status"]
            == "media_record_missing"
        )
        assert previous_job.status == UploadJob.Status.ERROR

    def test_video_deletion_without_job_preserves_pdf(self):
        pdf = RawPdfFile.objects.create(
            pk=self.video.pk, center=self.center, pdf_hash=uuid4().hex
        )
        media_id = self.video.pk
        response = self.client.delete(
            f"/api/media-management/force-remove/video/{media_id}/"
        )
        assert response.status_code == 200, response.content
        assert RawPdfFile.objects.filter(pk=pdf.pk).exists()

        response = self.client.delete(
            f"/api/media-management/force-remove/video/{media_id}/"
        )
        assert response.status_code == 404, response.content
        assert RawPdfFile.objects.filter(pk=pdf.pk).exists()

    def test_video_deletion_defers_during_playback(self):
        lease = create_video_stream_lease(self.video, file_type="processed")
        assert lease is not None
        response = self.client.delete(
            f"/api/media-management/force-remove/video/{self.video.pk}/"
        )
        assert response.status_code == 409, response.content
        assert VideoFile.objects.filter(pk=self.video.pk).exists()

    def test_pdf_deletion_preserves_job_with_integrity_failure(self):
        pdf = RawPdfFile.objects.create(
            pk=self.video.pk, center=self.center, pdf_hash=uuid4().hex
        )
        job = UploadJob.objects.create(
            source_center=self.center,
            content_type="application/pdf",
            content_hash=pdf.pdf_hash,
            status=UploadJob.Status.ANONYMIZED,
        )
        response = self.client.delete(
            f"/api/media-management/force-remove/pdf/{pdf.pk}/"
        )
        assert response.status_code == 200, response.content
        assert VideoFile.objects.filter(pk=self.video.pk).exists()
        job.refresh_from_db()
        assert job.status == UploadJob.Status.LOST
        assert job.error_code == UploadJob.ErrorCode.MEDIA_INTEGRITY_FAILED
        assert job.processing_provenance["media_integrity_missing_artifacts"] == [
            "raw_pdf_file"
        ]

    def test_pdf_force_removal_deletes_recorded_upload_and_drop(self):
        source = get_runtime_paths().import_report / f"{uuid4().hex}.pdf"
        atomic_write_file(destination=source, content=[b"private report"])
        digest = get_file_hash(source)
        pdf = RawPdfFile.objects.create(
            center=self.center,
            pdf_hash=digest,
            file=ContentFile(b"private report", name="raw.pdf"),
            processed_file=ContentFile(b"anonymous report", name="processed.pdf"),
        )
        job = UploadJob.objects.create(
            source_center=self.center,
            content_type="application/pdf",
            content_hash=digest,
            file=ContentFile(b"private report", name="upload.pdf"),
            status=UploadJob.Status.ERROR,
            error_code=UploadJob.ErrorCode.PROCESSING_FAILED,
            source_file_persisted=True,
            processing_provenance={"watched_path": str(source)},
        )
        upload = Path(job.file.path)
        raw_name, processed_name = pdf.file.name, pdf.processed_file.name
        assert raw_name and processed_name
        storage = pdf.file.storage
        response = self.client.delete(
            f"/api/media-management/force-remove/pdf/{pdf.pk}/"
        )
        assert response.status_code == 200, response.content
        assert not source.exists() and not upload.exists()
        assert not storage.exists(raw_name)
        assert not pdf.processed_file.storage.exists(processed_name)
        job.refresh_from_db()
        assert not job.file.name and not job.source_file_persisted
        assert job.cleanup_status == UploadJob.CleanupStatus.COMPLETED

    def test_pdf_force_removal_blocks_active_import(self):
        pdf = RawPdfFile.objects.create(center=self.center, pdf_hash=uuid4().hex)
        UploadJob.objects.create(
            source_center=self.center,
            content_type="application/pdf",
            content_hash=pdf.pdf_hash,
        )
        response = self.client.delete(
            f"/api/media-management/force-remove/pdf/{pdf.pk}/"
        )
        assert response.status_code == 409, response.content
        assert RawPdfFile.objects.filter(pk=pdf.pk).exists()

    def test_media_management_reset_status_for_video(self):
        response = self.client.post(
            f"/api/media-management/reset-status/{self.video.pk}/"
        )
        assert response.status_code == 200, response.content
        payload = response.json()
        assert payload["file_type"] == "video"
        assert payload["file_id"] == self.video.pk
        assert payload["new_status"] == "not_started"


@pytest.mark.django_db
@pytest.mark.parametrize("media_type", ["video", "pdf"])
@pytest.mark.parametrize(
    "flags,bucket",
    [
        ({}, "not_started"),
        ({"processing_error": True, "anonymization_validated": True}, "failed"),
        ({"anonymization_validated": True}, "validated"),
        ({"sensitive_meta_processed": True}, "done"),
        ({"processing_started": True, "frames_extracted": True}, "processing"),
        # Native in_progress statuses that a hand-maintained set left uncounted.
        ({"processing_started": True}, "processing"),
        ({"anonymized": True}, "processing"),
    ],
)
def test_media_stats_use_canonical_state(
    media_type: str, flags: dict[str, bool], bucket: str
) -> None:
    center = Center.objects.create(name="canonical-statistics")
    if media_type == "video":
        VideoFile.objects.create(
            center=center,
            raw_video_hash=uuid4().hex,
            state=create_media_state(VideoState, was_created=False, **flags),
        )
    else:
        report_flags = {
            key: value for key, value in flags.items() if key != "frames_extracted"
        }
        RawPdfFile.objects.create(
            center=center,
            pdf_hash=uuid4().hex,
            anonymized_text="Reviewed text",
            state=create_media_state(RawPdfState, **report_flags),
        )
    response = media_client(center).get("/api/media-management/status/")
    assert response.status_code == 200
    stats = response.json()["videos" if media_type == "video" else "pdfs"]
    assert stats["total"] == 1
    assert stats[bucket] == 1
    assert stats["unfinished"] == int(bucket not in {"done", "validated"})


@pytest.mark.django_db
@pytest.mark.parametrize("media_type", ["video", "pdf"])
@pytest.mark.parametrize("failed", [False, True])
def test_reset_returns_persisted_canonical_status(
    media_type: str, failed: bool
) -> None:
    center = Center.objects.create(name="canonical-reset")
    flags = dict(
        processing_error=failed,
        anonymization_validated=True,
        sensitive_meta_processed=True,
        anonymized=True,
    )
    if media_type == "video":
        media = VideoFile.objects.create(
            center=center,
            raw_video_hash=uuid4().hex,
            state=create_media_state(VideoState, **flags),
        )
    else:
        media = RawPdfFile.objects.create(
            center=center,
            pdf_hash=uuid4().hex,
            state=create_media_state(RawPdfState, **flags),
        )
    response = media_client(center).post(
        f"/api/media-management/reset-status/{media.pk}/"
    )
    assert response.status_code == 200
    media.refresh_from_db()
    assert media.state is not None
    assert response.json()["new_status"] == media.state.anonymization_status.value
    assert response.json()["new_status"] == ("failed" if failed else "not_started")
