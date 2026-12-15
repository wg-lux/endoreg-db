from __future__ import annotations

# pyright: reportPrivateUsage=false

import uuid
from dataclasses import replace
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from typing import Any, cast
from unittest.mock import MagicMock, Mock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from endoreg_db import tasks
from endoreg_db.services.imports.execution import ImportExecutionFence
from endoreg_db.models import AiModel, Center, LabelSet, ModelMeta, UploadJob
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.schemas.report_llm import ReportLlmDispatchResult
from endoreg_db.services.hub.ingest import (
    _VideoUploadImportAttempt,
    _execute_video_upload_import_attempt,
    _import_fenced_video_upload,
    process_upload_job,
)
from endoreg_db.services.hub.upload_job_import_lease import (
    UploadJobImportLease,
    UploadJobImportLeaseBusy,
    UploadJobImportLeaseLost,
    acquire_upload_job_import_lease,
)
from endoreg_db.services.hub.media_integrity import (
    MediaIntegrityResult,
    MediaIntegrityStatus,
)
from endoreg_db.utils.file_operations import atomic_write_file
from lx_dtypes.models.contracts.video_temporal_inference import (
    TemporalInferenceDispatchResult,
)
from tests.helpers.model_weights import ensure_managed_stub_weights


@pytest.fixture
def ingest_center(db: None) -> Center:
    return Center.objects.create(
        name="ingest-job-contract-center",
        display_name="Ingest Job Contract Center",
    )


def _create_upload_job(
    *,
    center: Center | None,
    content_type: str,
    filename: str,
) -> UploadJob:
    return UploadJob.objects.create(
        file=SimpleUploadedFile(
            name=filename,
            content=b"contract-source",
            content_type=content_type,
        ),
        content_type=content_type,
        source_center=center,
        source_system="contract-test",
        processing_provenance={"entrypoint": "api"},
    )


@pytest.mark.django_db
@pytest.mark.parametrize("identity", ["matching", "missing", "changed"])
def test_upload_source_checks_plaintext_identity_before_processing(
    ingest_center: Center, identity: str
) -> None:
    from endoreg_db.services.hub.ingest import _ensure_upload_job_local_file
    from endoreg_db.utils.hashs import get_file_hash
    from endoreg_db.utils.storage import ensure_local_file

    job = _create_upload_job(
        center=ingest_center, content_type="video/mp4", filename="source.mp4"
    )
    with ensure_local_file(job.file) as path:
        expected = get_file_hash(path)
    job.content_hash = (
        "0" * 64 if identity == "changed" else "" if identity == "missing" else expected
    )
    job.save(update_fields=["content_hash"])
    lease = acquire_upload_job_import_lease(
        upload_job_id=str(job.pk), owner="source-verifier"
    )
    if identity == "changed":
        with pytest.raises(OSError, match="content-hash verification"):
            with _ensure_upload_job_local_file(job, lease=lease):
                pytest.fail("changed source reached processing")
    else:
        with _ensure_upload_job_local_file(job, lease=lease) as verified:
            assert get_file_hash(verified) == expected
        job.refresh_from_db()
        assert job.content_hash == expected
    with job.file.open("rb") as source:
        assert source.read() == b"contract-source"


def _report_dispatch_result(
    status: str,
    *,
    reason: str | None = None,
) -> ReportLlmDispatchResult:
    return ReportLlmDispatchResult.model_validate(
        {
            "task_id": "report-task-id",
            "mode": "celery",
            "status": status,
            "operation": "report_llm_import",
            "queue": "llm_inference",
            "job_id": "report-job-id",
            "reason": reason,
        }
    )


class TestReportImportJobHandoff:
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("content_type", "filename"),
        [("application/pdf", "report.pdf"), ("text/plain", "report.txt")],
    )
    def test_dispatches_report_upload_with_the_import_job_contract(
        self,
        ingest_center: Center,
        content_type: str,
        filename: str,
    ) -> None:
        # Arrange
        upload_job = _create_upload_job(
            center=ingest_center,
            content_type=content_type,
            filename=filename,
        )
        dispatch_result = _report_dispatch_result("queued")

        # Act
        with patch(
            "endoreg_db.services.jobs.report_llm_jobs.dispatch_report_llm_import",
            return_value=dispatch_result,
        ) as dispatch:
            processed = process_upload_job(str(upload_job.pk))

        # Assert
        assert processed is True
        upload_job.refresh_from_db()
        assert (
            upload_job.processing_provenance["stored_upload_path"]
            == upload_job.file.name
        )
        dispatch.assert_called_once_with(
            upload_job_id=str(upload_job.pk),
            payload={"source": "upload_job"},
            resume_existing=True,
        )

    @pytest.mark.django_db
    @pytest.mark.parametrize("status", ["already_queued", "completed"])
    def test_accepts_idempotent_report_job_results(
        self,
        ingest_center: Center,
        status: str,
    ) -> None:
        # Arrange
        upload_job = _create_upload_job(
            center=ingest_center,
            content_type="application/pdf",
            filename=f"{status}.pdf",
        )

        # Act
        with patch(
            "endoreg_db.services.jobs.report_llm_jobs.dispatch_report_llm_import",
            return_value=_report_dispatch_result(status),
        ):
            processed = process_upload_job(str(upload_job.pk))

        # Assert
        assert processed is True
        assert (
            UploadJob.objects.get(pk=upload_job.pk).status
            == UploadJob.Status.PROCESSING
        )

    @pytest.mark.django_db
    def test_maps_lost_report_job_result_to_lost_upload(
        self,
        ingest_center: Center,
    ) -> None:
        # Arrange
        upload_job = _create_upload_job(
            center=ingest_center,
            content_type="application/pdf",
            filename="lost.pdf",
        )

        # Act
        with patch(
            "endoreg_db.services.jobs.report_llm_jobs.dispatch_report_llm_import",
            return_value=_report_dispatch_result("lost", reason="source missing"),
        ):
            processed = process_upload_job(str(upload_job.pk))

        # Assert
        upload_job.refresh_from_db()
        assert processed is False
        assert upload_job.status == UploadJob.Status.LOST

    @pytest.mark.django_db
    def test_maps_failed_report_job_result_to_error_upload(
        self,
        ingest_center: Center,
    ) -> None:
        # Arrange
        upload_job = _create_upload_job(
            center=ingest_center,
            content_type="application/pdf",
            filename="failed.pdf",
        )

        # Act
        with patch(
            "endoreg_db.services.jobs.report_llm_jobs.dispatch_report_llm_import",
            return_value=_report_dispatch_result("failed", reason="worker rejected"),
        ):
            processed = process_upload_job(str(upload_job.pk))

        # Assert
        upload_job.refresh_from_db()
        assert processed is False
        assert upload_job.status == UploadJob.Status.ERROR


@pytest.mark.django_db
def test_report_inline_failure_preserves_worker_error(
    ingest_center: Center, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _create_upload_job(
        center=ingest_center, content_type="application/pdf", filename="invalid.pdf"
    )
    monkeypatch.setenv("REPORT_LLM_JOB_MODE", "inline")
    assert process_upload_job(str(job.pk)) is False
    job.refresh_from_db()
    assert job.status == UploadJob.Status.ERROR
    assert job.error_code == UploadJob.ErrorCode.INVALID_INPUT
    assert job.storage_class == UploadJob.StorageClass.QUARANTINE
    assert job.retryable is False
    assert job.error_detail


@pytest.mark.django_db
def test_report_broker_failure_marks_original_upload_snapshot(
    ingest_center: Center, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = _create_upload_job(
        center=ingest_center, content_type="application/pdf", filename="broker.pdf"
    )
    monkeypatch.setenv("REPORT_LLM_JOB_MODE", "celery")
    with patch(
        "endoreg_db.tasks.run_report_llm_import_task.apply_async",
        side_effect=ConnectionError("report broker unavailable"),
    ):
        assert process_upload_job(str(job.pk)) is False
    job.refresh_from_db()
    assert job.status == UploadJob.Status.ERROR
    assert "report broker unavailable" in job.error_detail
    assert job.processing_provenance["processing_handoff"] == "llm_inference"


@pytest.mark.django_db
@pytest.mark.parametrize("new_epoch", [False, True])
@pytest.mark.parametrize("worker_status", ["processing", "error", "anonymized"])
def test_report_handoff_preserves_concurrent_provenance_and_epoch(
    ingest_center: Center, new_epoch: bool, worker_status: str
) -> None:
    job = _create_upload_job(
        center=ingest_center, content_type="application/pdf", filename="handoff.pdf"
    )

    def dispatch(**_kwargs: object) -> ReportLlmDispatchResult:
        current = UploadJob.objects.get(pk=job.pk)
        current.processing_provenance = {
            "entrypoint": "api",
            "media_integrity_reason": "retained",
        }
        if worker_status == "error":
            current.mark_error("worker failed")
        elif worker_status == "anonymized":
            current.mark_completed()
        if new_epoch:
            current.processing_fencing_token += 1
        current.save(
            update_fields=[
                "processing_provenance",
                "status",
                "processing_fencing_token",
            ]
        )
        return _report_dispatch_result("queued")

    with patch(
        "endoreg_db.services.jobs.report_llm_jobs.dispatch_report_llm_import",
        side_effect=dispatch,
    ):
        if new_epoch:
            with pytest.raises(
                UploadJobImportLeaseLost, match="superseded import epoch"
            ):
                process_upload_job(str(job.pk))
        else:
            assert process_upload_job(str(job.pk)) is (worker_status != "error")
    job.refresh_from_db()
    assert job.status == worker_status
    assert job.processing_provenance["media_integrity_reason"] == "retained"
    assert ("llm_job_id" in job.processing_provenance) is (
        not new_epoch and worker_status == "processing"
    )


class TestVideoImportJobHandoff:
    @pytest.mark.django_db
    def test_database_outage_preserves_import_source_lease_and_retry_budget(
        self,
        ingest_center: Center,
    ) -> None:
        from django.db import OperationalError
        from endoreg_db.services.hub.ingest import run_video_upload_import_job

        job = _create_upload_job(
            center=ingest_center,
            content_type="video/mp4",
            filename="recoverable.mp4",
        )
        original_source = job.file.name
        assert original_source is not None
        with (
            patch(
                "endoreg_db.services.hub.ingest._execute_video_upload_import_attempt",
                side_effect=OperationalError("connection lost"),
            ),
            pytest.raises(OperationalError),
        ):
            run_video_upload_import_job(
                str(job.pk), lease_owner="delivery", retry_on_busy=True
            )
        job.refresh_from_db()
        assert job.retry_count == 0
        assert job.file.name == original_source
        assert job.file.storage.exists(original_source)
        assert job.processing_lease_owner.startswith("execution-")
        assert job.status != UploadJob.Status.ANONYMIZED.value

    @pytest.mark.django_db
    def test_busy_delivery_retries_without_changing_upload_retry_budget(
        self,
        ingest_center: Center,
    ) -> None:
        from endoreg_db.services.hub.ingest import run_video_upload_import_job

        job = _create_upload_job(
            center=ingest_center,
            content_type="video/mp4",
            filename="busy.mp4",
        )
        acquire_upload_job_import_lease(
            upload_job_id=str(job.pk), owner="active-worker"
        )
        with pytest.raises(UploadJobImportLeaseBusy):
            run_video_upload_import_job(
                str(job.pk), lease_owner="task", retry_on_busy=True
            )
        assert run_video_upload_import_job(str(job.pk), lease_owner="task") is False
        job.refresh_from_db()
        assert job.retry_count == 0
        assert job.processing_lease_owner == "active-worker"

    @pytest.mark.django_db
    def test_completed_redelivery_does_not_acquire_or_execute(
        self,
        ingest_center: Center,
    ) -> None:
        from endoreg_db.services.hub.ingest import run_video_upload_import_job

        job = _create_upload_job(
            center=ingest_center,
            content_type="video/mp4",
            filename="completed.mp4",
        )
        UploadJob.objects.filter(pk=job.pk).update(
            status=UploadJob.Status.ANONYMIZED.value
        )
        with (
            patch(
                "endoreg_db.services.hub.ingest.check_upload_job_import_completion",
                return_value=MediaIntegrityResult(
                    ok=True,
                    status=MediaIntegrityStatus.OK,
                    reason="media integrity verified",
                    content_hash="completed",
                ),
            ),
            patch(
                "endoreg_db.services.hub.ingest._acquire_video_upload_import_lease"
            ) as acquire,
            patch(
                "endoreg_db.services.hub.ingest._execute_video_upload_import_attempt"
            ) as execute,
        ):
            assert (
                run_video_upload_import_job(str(job.pk), lease_owner="redelivery")
                is True
            )
        acquire.assert_not_called()
        execute.assert_not_called()

    @pytest.mark.django_db
    def test_completed_redelivery_without_media_is_lost_and_preserves_source(
        self, ingest_center: Center
    ) -> None:
        from endoreg_db.services.hub.ingest import run_video_upload_import_job

        job = _create_upload_job(
            center=ingest_center, content_type="video/mp4", filename="missing-media.mp4"
        )
        source_name = job.file.name
        assert source_name is not None
        UploadJob.objects.filter(pk=job.pk).update(
            status=UploadJob.Status.ANONYMIZED.value
        )
        with patch(
            "endoreg_db.services.hub.ingest._execute_video_upload_import_attempt"
        ) as execute:
            assert run_video_upload_import_job(str(job.pk)) is False
        job.refresh_from_db()
        assert job.status == UploadJob.Status.LOST
        assert job.error_code == UploadJob.ErrorCode.MEDIA_INTEGRITY_FAILED
        assert job.file.name == source_name
        assert job.file.storage.exists(source_name)
        assert job.retry_count == 0
        execute.assert_not_called()

    @pytest.mark.django_db
    def test_dispatches_video_upload_with_reserved_task_identity(
        self,
        ingest_center: Center,
    ) -> None:
        # Arrange
        upload_job = _create_upload_job(
            center=ingest_center,
            content_type="video/mp4",
            filename="video.mp4",
        )
        task_uuid = uuid.UUID("12345678-1234-5678-1234-567812345678")
        dispatcher = Mock()
        dispatcher.apply_async.return_value = Mock(id=task_uuid.hex)

        # Act
        with (
            patch("endoreg_db.services.hub.ingest.uuid.uuid4", return_value=task_uuid),
            patch(
                "endoreg_db.services.hub.ingest.queue_for_job_kind",
                return_value="ffmpeg_media",
            ),
            patch(
                "endoreg_db.services.hub.ingest.ensure_secure_transport_for_job_kind"
            ),
            patch(
                "endoreg_db.services.hub.ingest._video_upload_import_task_dispatcher",
                return_value=dispatcher,
            ),
        ):
            processed = process_upload_job(str(upload_job.pk))

        # Assert
        assert processed is True
        dispatcher.apply_async.assert_called_once_with(
            args=(str(upload_job.pk),),
            queue="ffmpeg_media",
            routing_key="ffmpeg_media",
            task_id=task_uuid.hex,
        )
        upload_job.refresh_from_db()
        assert upload_job.processing_lease_owner == f"queued-task:{task_uuid.hex}"

    @pytest.mark.django_db
    def test_passes_fenced_attempt_contract_to_video_import_service(
        self,
        ingest_center: Center,
        tmp_path: Path,
    ) -> None:
        # Arrange
        upload_job = _create_upload_job(
            center=ingest_center,
            content_type="video/mp4",
            filename="fenced.mp4",
        )
        owner = "video-task-owner"
        lease = UploadJobImportLease(
            upload_job_id=str(upload_job.pk),
            owner=owner,
            fencing_epoch=7,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        attempt = _VideoUploadImportAttempt(
            job_id=str(upload_job.pk),
            job=upload_job,
            lease=lease,
            owner=owner,
        )
        heartbeat = Mock(spec=["guard", "mutation_guard"])
        source_path = tmp_path / "fenced.mp4"
        atomic_write_file(destination=source_path, content=(b"video",))
        expected_attempt_id = uuid.uuid5(uuid.NAMESPACE_URL, owner).hex
        imported_video = VideoFile(center=ingest_center)
        import_kwargs: dict[str, object] = {}

        class ImportService:
            def import_and_anonymize_fenced(self, **kwargs: object) -> VideoFile:
                import_kwargs.update(kwargs)
                return imported_video

        # Act
        with (
            patch(
                "endoreg_db.services.hub.ingest._required_video_upload_processor_name",
                return_value="processor",
            ),
            patch(
                "endoreg_db.services.video_files.direct_import.VideoImportService",
                ImportService,
            ),
        ):
            result = _import_fenced_video_upload(
                attempt=attempt,
                heartbeat=heartbeat,
                file_path=source_path,
                center=ingest_center,
                provenance={},
            )

        # Assert
        assert result is imported_video
        assert import_kwargs["file_path"] == source_path
        assert import_kwargs["center_name"] == ingest_center.name
        assert import_kwargs["center_key"] == ingest_center.center_key
        assert import_kwargs["processor_name"] == "processor"
        assert import_kwargs["retry"] is False
        assert len(import_kwargs) == 6
        execution_fence = import_kwargs["execution_fence"]
        assert isinstance(execution_fence, ImportExecutionFence)
        assert execution_fence.attempt_id == expected_attempt_id
        assert execution_fence.guard == heartbeat.guard
        assert execution_fence.mutation_guard == heartbeat.mutation_guard

    @pytest.mark.django_db
    def test_rechecks_video_lease_after_import_service_error(
        self,
        ingest_center: Center,
        tmp_path: Path,
    ) -> None:
        # Arrange
        upload_job = _create_upload_job(
            center=ingest_center,
            content_type="video/mp4",
            filename="failing.mp4",
        )
        lease = UploadJobImportLease(
            upload_job_id=str(upload_job.pk),
            owner="failing-owner",
            fencing_epoch=2,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        attempt = _VideoUploadImportAttempt(
            job_id=str(upload_job.pk),
            job=upload_job,
            lease=lease,
            owner=lease.owner,
        )
        heartbeat = Mock()
        source_path = tmp_path / "failing.mp4"
        atomic_write_file(destination=source_path, content=(b"video",))

        # Act / Assert
        with (
            patch(
                "endoreg_db.services.hub.ingest._required_video_upload_processor_name",
                return_value="processor",
            ),
            patch(
                "endoreg_db.services.video_files.direct_import.VideoImportService.import_and_anonymize_fenced",
                side_effect=RuntimeError("import failed"),
            ),
            pytest.raises(RuntimeError, match="import failed"),
        ):
            _import_fenced_video_upload(
                attempt=attempt,
                heartbeat=heartbeat,
                file_path=source_path,
                center=ingest_center,
                provenance={},
            )

        heartbeat.guard.assert_called_once_with()

    @pytest.mark.django_db
    @pytest.mark.parametrize("dispatch_fails", [False, True])
    def test_releases_video_lease_before_source_cleanup(
        self,
        ingest_center: Center,
        tmp_path: Path,
        dispatch_fails: bool,
    ) -> None:
        upload_job = _create_upload_job(
            center=ingest_center,
            content_type="video/mp4",
            filename="cleanup-order.mp4",
        )
        lease = UploadJobImportLease(
            upload_job_id=str(upload_job.pk),
            owner="cleanup-order-owner",
            fencing_epoch=3,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        attempt = _VideoUploadImportAttempt(
            job_id=str(upload_job.pk),
            job=upload_job,
            lease=lease,
            owner=lease.owner,
        )
        heartbeat = Mock(lease=lease)
        heartbeat_manager = MagicMock()
        heartbeat_manager.__enter__.return_value = heartbeat
        source_path = tmp_path / "cleanup-order.mp4"
        atomic_write_file(destination=source_path, content=(b"video",))
        events: list[str] = []

        def record_heartbeat_exit(*_args: object) -> None:
            events.append("heartbeat_stopped")

        def record_lease_release(_lease: UploadJobImportLease) -> None:
            events.append("lease_released")

        def record_source_cleanup(_job: UploadJob) -> None:
            events.append("source_cleaned")

        def record_completion(**_kwargs: object) -> UploadJob:
            events.append("upload_completed")
            return upload_job

        def record_prediction_dispatch(**_kwargs: object) -> None:
            events.append("prediction_dispatched")
            if dispatch_fails:
                raise RuntimeError("Required prediction broker unavailable")

        heartbeat_manager.__exit__.side_effect = record_heartbeat_exit

        with (
            patch(
                "endoreg_db.services.hub.ingest._validate_fenced_video_upload_source",
                return_value=(upload_job, ingest_center),
            ),
            patch(
                "endoreg_db.services.hub.ingest.UploadJobImportLeaseHeartbeat",
                return_value=heartbeat_manager,
            ),
            patch(
                "endoreg_db.services.hub.ingest._mark_fenced_video_upload_processing",
                return_value=(upload_job, {}),
            ),
            patch(
                "endoreg_db.services.hub.ingest._ensure_upload_job_local_file",
                return_value=nullcontext(source_path),
            ),
            patch(
                "endoreg_db.services.hub.ingest._import_fenced_video_upload",
                return_value=None,
            ),
            patch(
                "endoreg_db.services.hub.ingest._complete_fenced_video_upload",
                side_effect=record_completion,
            ),
            patch(
                "endoreg_db.services.hub.ingest.release_upload_job_import_lease",
                side_effect=record_lease_release,
            ),
            patch(
                "endoreg_db.services.hub.ingest.cleanup_upload_job_source",
                side_effect=record_source_cleanup,
            ),
            patch(
                "endoreg_db.services.hub.ingest._dispatch_video_upload_prediction",
                side_effect=record_prediction_dispatch,
            ),
        ):
            if dispatch_fails:
                with pytest.raises(RuntimeError, match="broker unavailable"):
                    _execute_video_upload_import_attempt(attempt)
                assert events == ["prediction_dispatched", "heartbeat_stopped"]
                assert source_path.exists()
                return
            result = _execute_video_upload_import_attempt(attempt)

        assert result is True
        assert events == [
            "prediction_dispatched",
            "upload_completed",
            "heartbeat_stopped",
            "lease_released",
            "source_cleaned",
        ]


class TestInvalidIngestJobInputs:
    @pytest.mark.django_db
    def test_marks_upload_without_stored_file_as_lost(
        self,
        ingest_center: Center,
    ) -> None:
        # Arrange
        upload_job = UploadJob.objects.create(
            file="",
            content_type="application/pdf",
            source_center=ingest_center,
        )

        # Act
        processed = process_upload_job(str(upload_job.pk))

        # Assert
        upload_job.refresh_from_db()
        assert processed is False
        assert upload_job.status == UploadJob.Status.LOST

    @pytest.mark.django_db
    def test_marks_upload_without_center_as_configuration_error(self) -> None:
        # Arrange
        upload_job = _create_upload_job(
            center=None,
            content_type="application/pdf",
            filename="no-center.pdf",
        )

        # Act
        processed = process_upload_job(str(upload_job.pk))

        # Assert
        upload_job.refresh_from_db()
        assert processed is False
        assert upload_job.error_code == UploadJob.ErrorCode.INVALID_CONFIGURATION


class TestCeleryImportTaskAdapters:
    def test_video_task_forwards_request_id_as_lease_owner(self) -> None:
        # Arrange
        task = cast(Any, tasks.run_video_upload_import_task)
        task.push_request(id="video-worker-task-id")

        try:
            # Act
            with patch(
                "endoreg_db.services.hub.ingest.run_video_upload_import_job",
                return_value=True,
            ) as run_import:
                result = task.run(123)
        finally:
            task.pop_request()

        # Assert
        assert result is True
        run_import.assert_called_once_with(
            "123",
            lease_owner="video-worker-task-id",
            retry_on_busy=True,
        )

    def test_video_task_retries_busy_lease_without_import_failure(self) -> None:
        from celery.exceptions import Retry

        task = cast(Any, tasks.run_video_upload_import_task)
        error = UploadJobImportLeaseBusy("active worker", retry_after_seconds=17)
        assert task.max_retries is None
        assert cast(Any, tasks.video_hls_materialization).max_retries is None
        with (
            patch(
                "endoreg_db.services.hub.ingest.run_video_upload_import_job",
                side_effect=error,
            ),
            patch.object(task, "retry", side_effect=Retry()) as retry,
            pytest.raises(Retry),
        ):
            task.run("123")
        retry.assert_called_once_with(exc=error, countdown=17, max_retries=None)

    def test_report_task_normalizes_and_forwards_job_id(self) -> None:
        # Arrange / Act
        with patch(
            "endoreg_db.services.jobs.report_llm_jobs._run_report_llm_import_job",
            return_value=True,
        ) as run_import:
            result = cast(Any, tasks.run_report_llm_import_task).run(123)

        # Assert
        assert result is True
        run_import.assert_called_once_with("123")


@pytest.mark.django_db
@pytest.mark.parametrize("first_status", ["failed", "busy", "completed"])
def test_required_prediction_pins_model_before_handoff_and_replays(
    ingest_center: Center,
    unique_ai_model: AiModel,
    base_labelset: LabelSet,
    first_status: str,
) -> None:
    from endoreg_db.models.media.video.video_file import VideoFile
    from endoreg_db.services.hub.ingest import _dispatch_video_upload_prediction

    pinned = ModelMeta.objects.create(
        name="prediction-pin-contract",
        version="1",
        model=unique_ai_model,
        labelset=base_labelset,
        description="Pinned model version for the handoff contract",
    )
    ensure_managed_stub_weights(pinned, suffix="prediction_pin_contract.safetensors")
    unique_ai_model.active_meta = pinned
    unique_ai_model.save(update_fields=["active_meta"])
    job = _create_upload_job(
        center=ingest_center, content_type="video/mp4", filename="prediction.mp4"
    )
    job.processing_provenance = {"prediction_model_name": unique_ai_model.name}
    job.save(update_fields=["processing_provenance"])
    video = VideoFile.objects.create(
        center=ingest_center, raw_video_hash="d" * 64, processed_video_hash="e" * 64
    )
    lease = acquire_upload_job_import_lease(
        upload_job_id=str(job.pk), owner="prediction-contract-owner"
    )
    first_result = TemporalInferenceDispatchResult(
        task_id="prediction-task",
        mode="celery",
        status=first_status,
        video_id=video.pk,
        model_meta_id=pinned.pk,
        queue="inference",
    )
    dispatch = Mock(return_value=first_result)

    def replay() -> None:
        _dispatch_video_upload_prediction(
            job_id=str(job.pk),
            video=video,
            provenance={"prediction_model_name": unique_ai_model.name},
            lease=lease,
        )

    with patch(
        "endoreg_db.services.video_files.temporal_inference.dispatch_video_temporal_inference",
        dispatch,
    ):
        if first_status in {"failed", "busy"}:
            with pytest.raises(RuntimeError, match="handoff failed"):
                replay()
        else:
            replay()
        job.refresh_from_db()
        assert job.processing_provenance["prediction_model_meta_id"] == pinned.pk
        dispatch.return_value = replace(first_result, status="completed")
        with patch.object(
            AiModel.objects,
            "get",
            side_effect=AssertionError("must retain pinned model"),
        ):
            replay()
    assert dispatch.call_count == 2
    assert dispatch.call_args.kwargs["model_meta_id"] == pinned.pk
    assert dispatch.call_args.kwargs["upload_job_id"] == str(job.pk)


@pytest.mark.django_db
@pytest.mark.parametrize("outcome", ["failed", "incomplete", "completed"])
def test_video_watcher_inline_fallback_uses_fenced_worker_without_broker(
    ingest_center: Center, tmp_path: Path, outcome: str
) -> None:
    from endoreg_db.services.hub.ingest import _run_watcher_upload_job_inline
    from endoreg_db.utils.hashs import get_file_hash

    job = _create_upload_job(
        center=ingest_center, content_type="video/mp4", filename="inline.mp4"
    )
    source = tmp_path / "inline.mp4"
    atomic_write_file(destination=source, content=(b"contract-source",))
    job.content_hash = get_file_hash(source)
    job.save(update_fields=["content_hash"])

    def execute(job_id: str) -> bool:
        assert job_id == str(job.pk)
        if outcome == "completed":
            job.mark_completed()
        return outcome != "failed"

    with (
        patch(
            "endoreg_db.services.hub.ingest.run_video_upload_import_job",
            side_effect=execute,
        ) as worker,
        patch(
            "endoreg_db.services.hub.ingest.process_upload_job",
            side_effect=AssertionError("inline fallback must not requeue"),
        ),
    ):
        if outcome == "completed":
            result = _run_watcher_upload_job_inline(
                upload_job=job,
                watched_path=source,
                normalized_type="video",
                source_center=ingest_center,
                processor_name="configured-processor",
            )
            assert result.is_successful
            assert not source.exists()
        else:
            with pytest.raises(
                RuntimeError, match="Fenced inline watcher video import"
            ):
                _run_watcher_upload_job_inline(
                    upload_job=job,
                    watched_path=source,
                    normalized_type="video",
                    source_center=ingest_center,
                    processor_name="configured-processor",
                )
            assert source.exists()
        worker.assert_called_once_with(str(job.pk))
