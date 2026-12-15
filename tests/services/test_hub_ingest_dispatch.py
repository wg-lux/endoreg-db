from __future__ import annotations

# pyright: reportUnknownVariableType=false
from unittest.mock import Mock, patch

from celery.result import AsyncResult
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from endoreg_db.models import Center, ReportLlmInferenceJob, UploadJob
from endoreg_db.services.hub.ingest import (
    _reserve_video_upload_import_handoff,  # pyright: ignore[reportPrivateUsage]
    create_or_reuse_upload_job,
    process_upload_job,
    start_upload_job_processing,
)


class UploadJobDispatchTests(TestCase):
    center: Center

    def setUp(self) -> None:
        self.center = Center.objects.create(
            name="dispatch-center",
            display_name="Dispatch Center",
        )

    def _create_upload_job(self) -> UploadJob:
        return UploadJob.objects.create(
            file=SimpleUploadedFile(
                name="dispatch.pdf",
                content=b"%PDF-1.4\n%%EOF\n",
                content_type="application/pdf",
            ),
            content_type="application/pdf",
            source_center=self.center,
            source_system="api",
            processing_provenance={"entrypoint": "api"},
        )

    def test_start_upload_job_processing_dispatches_inline_when_no_task_dispatcher(
        self,
    ):
        upload_job = self._create_upload_job()
        assert upload_job.storage_class == UploadJob.StorageClass.INGEST
        assert upload_job.storage_tier == UploadJob.StorageTier.UPLOAD_API
        assert upload_job.retention_policy == UploadJob.RetentionPolicy.PRESERVE_SOURCE

        with patch(
            "endoreg_db.services.hub.ingest.process_upload_job",
            return_value=True,
        ) as process_upload_job:
            handoff_mode = start_upload_job_processing(upload_job=upload_job)

        upload_job.refresh_from_db()
        assert handoff_mode == "inline"
        process_upload_job.assert_called_once_with(str(upload_job.id))
        assert upload_job.processing_provenance["processing_handoff"] == "inline"
        assert upload_job.processing_provenance["ingest_mode"] == "api"
        assert (
            upload_job.processing_provenance["source_center_key"]
            == self.center.center_key
        )
        assert (
            upload_job.processing_provenance["retention_policy"]
            == UploadJob.RetentionPolicy.PRESERVE_SOURCE
        )

    def test_start_upload_job_processing_dispatches_to_celery_when_available(self):
        upload_job = self._create_upload_job()
        task_dispatcher = Mock()

        handoff_mode = start_upload_job_processing(
            upload_job=upload_job,
            task_dispatcher=task_dispatcher,
        )

        upload_job.refresh_from_db()
        assert handoff_mode == "celery"
        task_dispatcher.apply_async.assert_called_once_with(
            args=(str(upload_job.id),),
            queue="pipeline",
            routing_key="pipeline",
        )
        assert upload_job.processing_provenance["processing_handoff"] == "celery"

    def test_start_upload_job_processing_marks_job_error_when_dispatch_fails(self):
        upload_job = self._create_upload_job()
        task_dispatcher = Mock()
        task_dispatcher.apply_async.side_effect = RuntimeError("queue unavailable")

        with self.assertRaises(RuntimeError, msg="queue unavailable"):
            start_upload_job_processing(
                upload_job=upload_job,
                task_dispatcher=task_dispatcher,
            )

        upload_job.refresh_from_db()
        assert upload_job.status == UploadJob.Status.ERROR
        assert (
            "Failed to start processing: queue unavailable" in upload_job.error_detail
        )

    def test_start_upload_job_processing_raises_when_inline_processing_fails(self):
        upload_job = self._create_upload_job()

        def _mark_error(job_id: str) -> bool:
            assert job_id == str(upload_job.id)
            upload_job.mark_error("inline processing failed")
            return False

        with (
            patch(
                "endoreg_db.services.hub.ingest.process_upload_job",
                side_effect=_mark_error,
            ),
            self.assertRaises(RuntimeError, msg="inline processing failed"),
        ):
            start_upload_job_processing(upload_job=upload_job)

        upload_job.refresh_from_db()
        assert upload_job.status == UploadJob.Status.ERROR
        assert (
            "Failed to start processing: inline processing failed"
            in upload_job.error_detail
        )

    def test_video_upload_import_reservation_locks_only_upload_job_row(self):
        job = UploadJob.objects.create(
            file=SimpleUploadedFile(
                name="dispatch.mp4",
                content=b"video",
                content_type="video/mp4",
            ),
            content_type="video/mp4",
            source_center=self.center,
            source_system="api",
            processing_provenance={"entrypoint": "api"},
        )

        with CaptureQueriesContext(connection) as queries:
            reserved_job, reserved_lease, should_dispatch = (
                _reserve_video_upload_import_handoff(
                    upload_job_id=str(job.pk),
                    queue="ffmpeg_media",
                    task_id="video-import-task-id",
                )
            )

        assert reserved_job.pk == job.pk
        assert reserved_job.status == UploadJob.Status.PROCESSING
        assert reserved_lease is not None
        assert reserved_lease.owner == "queued-task:video-import-task-id"
        assert should_dispatch is True
        joined_locks = [
            query["sql"]
            for query in queries.captured_queries
            if "FOR UPDATE" in query["sql"] and "JOIN" in query["sql"]
        ]
        assert joined_locks
        assert all(
            sql.rstrip().endswith('FOR UPDATE OF "endoreg_db_uploadjob"')
            for sql in joined_locks
        )

    def test_create_or_reuse_upload_job_normalizes_provenance_contract(self):
        with patch("endoreg_db.services.hub.audit.logger.info") as audit_log:
            upload_job, created = create_or_reuse_upload_job(
                uploaded_file=SimpleUploadedFile(
                    name="dispatch.pdf",
                    content=b"%PDF-1.4\n%%EOF\n",
                    content_type="application/pdf",
                ),
                content_type="application/pdf",
                source_center=self.center,
                source_system="site-a",
                processing_provenance={"custom_marker": "present"},
            )

        assert created is True
        assert upload_job.processing_provenance["entrypoint"] == "api"
        assert upload_job.processing_provenance["ingest_mode"] == "api"
        assert upload_job.processing_provenance["source_system"] == "site-a"
        assert (
            upload_job.processing_provenance["content_hash"] == upload_job.content_hash
        )
        assert (
            upload_job.processing_provenance["source_center_key"]
            == self.center.center_key
        )
        assert (
            upload_job.processing_provenance["storage_tier"]
            == UploadJob.StorageTier.UPLOAD_API
        )
        assert (
            upload_job.processing_provenance["retention_policy"]
            == UploadJob.RetentionPolicy.PRESERVE_SOURCE
        )
        assert upload_job.processing_provenance["custom_marker"] == "present"
        audit_log.assert_called()
        assert "hub.upload_job_created" in audit_log.call_args.args[0]

    def test_process_upload_job_dispatches_report_spacy_fallback_to_pipeline(self):
        upload_job = self._create_upload_job()

        with patch(
            "endoreg_db.tasks.run_report_llm_import_task.apply_async",
            return_value=AsyncResult("llm-import-task"),
        ) as apply_async:
            processed = process_upload_job(str(upload_job.id))

        upload_job.refresh_from_db()
        assert processed is True
        assert upload_job.status == UploadJob.Status.PROCESSING
        apply_async.assert_called_once()
        assert apply_async.call_args.kwargs["queue"] == "pipeline"
        assert apply_async.call_args.kwargs["routing_key"] == "pipeline"
        assert ReportLlmInferenceJob.objects.filter(upload_job=upload_job).exists()
        assert upload_job.source_file_delete_eligible_at is None
        assert (
            upload_job.processing_provenance["stored_upload_path"]
            == upload_job.file.name
        )
        assert upload_job.processing_provenance["llm_queue"] == "pipeline"

    def test_process_upload_job_reuses_active_video_import_handoff(self):
        upload_job = UploadJob.objects.create(
            file=SimpleUploadedFile(
                name="dispatch.mp4",
                content=b"\x00\x00\x00\x18ftypmp42",
                content_type="video/mp4",
            ),
            content_type="video/mp4",
            source_center=self.center,
            source_system="api",
            status=UploadJob.Status.PROCESSING,
            processing_provenance={
                "entrypoint": "api",
                "video_import_task_id": "existing-video-import-task",
                "video_import_queue": "ffmpeg_media",
            },
        )

        with patch(
            "endoreg_db.tasks.run_video_upload_import_task.apply_async",
        ) as apply_async:
            processed = process_upload_job(str(upload_job.id))

        assert processed is True
        apply_async.assert_not_called()

    def test_process_upload_job_redispatches_video_retry_with_stale_task_id(self):
        upload_job = UploadJob.objects.create(
            file=SimpleUploadedFile(
                name="retry.mp4",
                content=b"\x00\x00\x00\x18ftypmp42",
                content_type="video/mp4",
            ),
            content_type="video/mp4",
            source_center=self.center,
            source_system="watcher",
            status=UploadJob.Status.PROCESSING,
            retry_count=1,
            processing_provenance={
                "entrypoint": "watcher",
                "video_import_task_id": "stale-video-import-task",
                "video_import_queue": "ffmpeg_media",
            },
        )

        with patch(
            "endoreg_db.tasks.run_video_upload_import_task.apply_async",
            return_value=AsyncResult("retry-video-import-task"),
        ) as apply_async:
            processed = process_upload_job(str(upload_job.id))

        upload_job.refresh_from_db()
        assert processed is True
        apply_async.assert_called_once()
        assert apply_async.call_args.kwargs["queue"] == "ffmpeg_media"
        assert apply_async.call_args.kwargs["routing_key"] == "ffmpeg_media"
        assert (
            upload_job.processing_provenance["video_import_task_id"]
            == "retry-video-import-task"
        )
        assert apply_async.call_args.kwargs["task_id"] != "stale-video-import-task"
        assert (
            upload_job.processing_provenance["video_import_task_id"]
            != "stale-video-import-task"
        )
        assert upload_job.processing_fencing_token == 1
