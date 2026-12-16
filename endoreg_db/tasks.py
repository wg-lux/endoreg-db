# pyright: reportPrivateUsage=false
from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from celery import shared_task, current_app
from celery.signals import worker_ready

from endoreg_db.services.jobs.heavy_jobs import MediaJobPriority


@worker_ready.connect
def resume_import_stacks_on_worker_restart(**_kwargs: object) -> None:
    """Existing maintenance routing rediscoveries also run after a worker restart."""
    from endoreg_db.services.jobs.heavy_jobs import WorkloadQueue, queue_name

    queue = queue_name(WorkloadQueue.MAINTENANCE)
    current_app.send_task(
        "endoreg_db.retry_due_upload_jobs", queue=queue, routing_key=queue
    )


if TYPE_CHECKING:
    from celery import Task


@shared_task(
    name="endoreg_db.video_upload_import",
    priority=MediaJobPriority.BACKGROUND,
    bind=True,
    max_retries=None,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
    time_limit=60 * 60 * 6,
    soft_time_limit=60 * 60 * 5,
)
def run_video_upload_import_task(_task: Task[[str], bool], job_id: str) -> bool:
    from django.db import DatabaseError
    from endoreg_db.services.jobs.error_handling import retry_database_operation
    from endoreg_db.services.hub.ingest import run_video_upload_import_job
    from endoreg_db.services.hub.upload_job_import_lease import UploadJobImportLeaseBusy

    try:
        return run_video_upload_import_job(
            str(job_id),
            lease_owner=str(_task.request.id),
            retry_on_busy=True,
        )
    except UploadJobImportLeaseBusy as exc:
        # Waiting for a live or recently lost worker is not an import failure.
        # Retry until completion or lease expiry without consuming UploadJob's
        # processing retry budget or acknowledging a stranded delivery.
        raise _task.retry(
            exc=exc,
            countdown=exc.retry_after_seconds,
            max_retries=None,
        ) from exc
    except DatabaseError as exc:
        retry_database_operation(
            retry=_task.retry,
            error=exc,
            retries=_task.request.retries,
            job_name="video_upload_import",
            subject_id=job_id,
        )


@shared_task(
    name="endoreg_db.video_reimport",
    priority=MediaJobPriority.BACKGROUND,
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
    time_limit=60 * 60 * 6,
    soft_time_limit=60 * 60 * 5,
)
def run_video_reimport_task(
    _task: Task[[int, int | None], bool],
    video_id: int,
    history_id: int | None = None,
) -> bool:
    from endoreg_db.services.media.operation_gate import MediaOperationDeferred
    from endoreg_db.services.jobs.error_handling import retry_deferred_media_operation
    from endoreg_db.services.jobs.video_reimport_jobs import _run_video_reimport_job

    try:
        return _run_video_reimport_job(
            int(video_id),
            history_id=int(history_id) if history_id is not None else None,
        )
    except MediaOperationDeferred as exc:
        retry_deferred_media_operation(
            retry=_task.retry,
            error=exc,
            job_name="video_reimport",
            video_id=video_id,
        )


@shared_task(
    name="endoreg_db.frame_annotation_export",
    priority=MediaJobPriority.BACKGROUND,
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
)
def run_frame_annotation_export_task(_task: Task[[str], str], job_id: str) -> str:
    from endoreg_db.services.media.frame_annotation_export_jobs import (
        run_frame_annotation_export_job,
    )

    return str(run_frame_annotation_export_job(job_id).status)


@shared_task(
    name="endoreg_db.video_fps_normalization",
    priority=MediaJobPriority.BACKGROUND,
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
    time_limit=60 * 60 * 6,
    soft_time_limit=60 * 60 * 5,
)
def run_video_fps_normalization_task(
    _task: Task[[int, int], bool],
    video_id: int,
    history_id: int,
) -> bool:
    from endoreg_db.services.jobs.video_fps_normalization_jobs import (
        _run_video_fps_normalization,
    )

    return _run_video_fps_normalization(int(video_id), int(history_id))


@shared_task(
    name="endoreg_db.video_anonymization_correction",
    priority=MediaJobPriority.BACKGROUND,
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
    time_limit=60 * 60 * 6,
    soft_time_limit=60 * 60 * 5,
)
def run_video_anonymization_correction_task(
    _task: Task[[int, int], dict[str, object]],
    video_id: int,
    history_id: int,
) -> dict[str, object]:
    from endoreg_db.services.jobs.error_handling import retry_deferred_media_operation
    from endoreg_db.services.jobs.video_correction_jobs import (
        run_video_anonymization_correction,
    )
    from endoreg_db.services.media.operation_gate import MediaOperationDeferred

    try:
        return run_video_anonymization_correction(int(video_id), int(history_id))
    except MediaOperationDeferred as exc:
        retry_deferred_media_operation(
            retry=_task.retry,
            error=exc,
            job_name="video_anonymization_correction",
            video_id=video_id,
        )


@shared_task(
    name="endoreg_db.video_post_validation_rebuild",
    priority=MediaJobPriority.BACKGROUND,
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
)
def run_video_post_validation_rebuild_task(
    _task: Task[[int, bool, int | None], bool],
    video_id: int,
    only_validated: bool = False,
    history_id: int | None = None,
) -> bool:
    from endoreg_db.services.media.operation_gate import MediaOperationDeferred
    from endoreg_db.services.jobs.error_handling import retry_deferred_media_operation
    from endoreg_db.services.jobs.video_post_validation_jobs import (
        _run_video_post_validation_rebuild,
    )

    try:
        return _run_video_post_validation_rebuild(
            int(video_id),
            only_validated=bool(only_validated),
            history_id=int(history_id) if history_id is not None else None,
        )
    except MediaOperationDeferred as exc:
        retry_deferred_media_operation(
            retry=_task.retry,
            error=exc,
            job_name="video_post_validation_rebuild",
            video_id=video_id,
        )


@shared_task(
    name="endoreg_db.tasks.video_hls_materialization",
    bind=True,
    max_retries=None,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
    time_limit=60 * 60 * 6,
    soft_time_limit=60 * 60 * 5,
)
def video_hls_materialization(
    _task: Task[[int, str, bool, int, str], dict[str, object]],
    video_id: int,
    artifact_kind: str = "processed",
    force: bool = False,
    reserved_artifact_id: int | None = None,
    reservation_key_id: str | None = None,
) -> dict[str, object]:
    import logging

    from django.db import DatabaseError
    from endoreg_db.services.jobs.error_handling import retry_database_operation

    from endoreg_db.exceptions import MediaOperationDeferred
    from endoreg_db.services.streaming.hls_media import (
        HlsAttemptSettledError,
        HlsSourceMissing,
        hls_result_is_ready,
        materialize_video_hls,
    )
    from endoreg_db.services.jobs.error_handling import retry_deferred_media_operation
    from endoreg_db.services.video_storage.workflow import (
        VideoStorageNormalizationError,
    )
    from endoreg_db.utils.structured_logging import (
        emit_structured_event,
        hash_identifier,
    )

    if reserved_artifact_id is None or reservation_key_id is None:
        raise ValueError("HLS Celery tasks require a durable reservation identity")

    try:
        result = materialize_video_hls(
            int(video_id),
            artifact_kind=str(artifact_kind),
            force=bool(force),
            reserved_artifact_id=int(reserved_artifact_id),
            reservation_key_id=str(reservation_key_id),
        )
    except HlsAttemptSettledError:
        # A promoted playback delivery and its bulk original share one attempt.
        emit_structured_event(
            logging.getLogger("endoreg_db.jobs"),
            "job.skipped_settled_attempt",
            job_name="video_hls_materialization",
            subject_id_sha256=hash_identifier(video_id),
        )
        return {
            "video_id": int(video_id),
            "artifact_kind": str(artifact_kind),
            "status": "already_settled",
        }
    except DatabaseError as exc:
        retry_database_operation(
            retry=_task.retry,
            error=exc,
            retries=_task.request.retries,
            job_name="video_hls_materialization",
            subject_id=video_id,
        )
    except MediaOperationDeferred as exc:
        retry_deferred_media_operation(
            retry=_task.retry,
            error=exc,
            job_name="video_hls_materialization",
            video_id=video_id,
        )
    except Exception as exc:
        # Celery records exception strings and tracebacks in its result backend.
        if isinstance(exc, VideoStorageNormalizationError):
            reason = "video_storage_validation_failed"
        elif isinstance(exc, HlsSourceMissing):
            reason = "missing_source"
        else:
            reason = "hls_materialization_failed"
        emit_structured_event(
            logging.getLogger("endoreg_db.jobs"),
            "job.failed_terminal",
            level=logging.ERROR,
            job_name="video_hls_materialization",
            subject_id_sha256=hash_identifier(video_id),
            error_code=reason,
            retryable=False,
        )
        if not isinstance(exc, VideoStorageNormalizationError):
            raise RuntimeError(reason) from None
        return {
            "video_id": int(video_id),
            "artifact_kind": str(artifact_kind),
            "status": "failed_validation",
            "retryable": False,
        }
    result_payload = result.as_dict()
    if result_payload.get("status") == "already_materializing":
        raise _task.retry(
            exc=RuntimeError("HLS reservation is still materializing"),
            countdown=60,
            max_retries=None,
        )
    if not hls_result_is_ready(result_payload.get("status")):
        raise RuntimeError(
            "HLS materialization ended with a non-ready terminal status."
        )
    return result_payload


@shared_task(
    name="endoreg_db.segment_annotation_expansion",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
    time_limit=60 * 60,
    soft_time_limit=60 * 55,
)
def run_segment_annotation_expansion_task(
    _task: Task[[int, list[int], str, str | None, bool, bool], dict[str, int]],
    video_id: int,
    segment_ids: list[int],
    information_source_name: str = "manual_annotation",
    annotator: str | None = None,
    dispatch_post_validation_rebuild: bool = False,
    mark_complete_without_rebuild: bool = False,
) -> dict[str, int]:
    from endoreg_db.services.annotations.segment_annotations import (
        ensure_segment_annotations,
        segment_annotation_integrity_errors,
    )
    from endoreg_db.models.label.label_video_segment.label_video_segment import (
        LabelVideoSegment,
    )
    from endoreg_db.models.media.video.video_file import VideoFile
    from endoreg_db.services.annotations.segment_validation_workflow import (
        mark_segment_annotations_complete_without_cleanup,
    )
    from endoreg_db.services.jobs.video_post_validation_jobs import (
        dispatch_video_post_validation_rebuild,
    )

    segments = LabelVideoSegment.objects.filter(video_file_id=video_id)
    if segment_ids:
        segments = segments.filter(pk__in=segment_ids)
    if dispatch_post_validation_rebuild or mark_complete_without_rebuild:
        selected_ids = set(segments.values_list("pk", flat=True))
        if not selected_ids or (segment_ids and selected_ids != set(segment_ids)):
            raise ValueError(
                "Segment validation selection is missing or belongs to another video."
            )
    stats = ensure_segment_annotations(
        video_ids=[int(video_id)] if not segment_ids else None,
        segment_ids=[int(segment_id) for segment_id in segment_ids],
        information_source_name=str(information_source_name),
        annotator=annotator,
        commit=True,
    )
    if dispatch_post_validation_rebuild or mark_complete_without_rebuild:
        selected = list(
            segments.select_related("label", "source", "prediction_meta__model_meta")
        )
        if (
            segment_ids
            and {int(segment.pk) for segment in selected} != set(segment_ids)
        ) or not selected:
            raise ValueError(
                "Segment validation selection is missing or belongs to another video."
            )
        if segment_annotation_integrity_errors(selected, annotator=annotator):
            raise ValueError(
                "Segment validation did not create complete frame annotations."
            )
    if dispatch_post_validation_rebuild:
        dispatch_video_post_validation_rebuild(
            video_id=int(video_id),
            only_validated=True,
        )
    elif mark_complete_without_rebuild:
        video = VideoFile.objects.get(pk=int(video_id))
        mark_segment_annotations_complete_without_cleanup(video)
    return stats


@shared_task(
    name="endoreg_db.video_temporal_inference",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
)
def run_video_temporal_inference_task(
    _task: Task[
        [
            int,
            int,
            int | None,
            bool,
            bool,
            float,
            int,
            dict[str, Any] | None,
            bool,
            int,
            str | None,
        ],
        bool,
    ],
    video_id: int,
    model_meta_id: int,
    history_id: int | None = None,
    replace_prediction_segments: bool = True,
    delete_frames_after: bool = True,
    ocr_frame_fraction: float = 0.001,
    ocr_cap: int = 10,
    temporal_options: dict[str, Any] | None = None,
    test_run: bool = False,
    n_test_frames: int = 10,
    frame_source_mode: str | None = None,
) -> bool:
    from endoreg_db.services.video_files.temporal_inference import (
        run_video_temporal_inference,
    )

    kwargs: dict[str, Any] = {
        "model_meta_id": int(model_meta_id),
        "history_id": int(history_id) if history_id is not None else None,
        "replace_prediction_segments": bool(replace_prediction_segments),
        "delete_frames_after": bool(delete_frames_after),
        "ocr_frame_fraction": float(ocr_frame_fraction),
        "ocr_cap": int(ocr_cap),
        "temporal_options": temporal_options or {},
        "test_run": bool(test_run),
        "n_test_frames": int(n_test_frames),
    }
    if frame_source_mode is not None:
        kwargs["frame_source_mode"] = frame_source_mode

    return run_video_temporal_inference(int(video_id), **kwargs)


@shared_task(
    name="endoreg_db.model_training",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
    time_limit=60 * 60 * 24,
    soft_time_limit=60 * 60 * 24 - 300,
)
def run_model_training_task(
    _task: Task[..., bool],
    run_id: str,
    command_kwargs: dict[str, Any] | None = None,
) -> bool:
    from endoreg_db.services.jobs.model_training_jobs import _execute_model_training_run

    _execute_model_training_run(
        str(run_id),
        command_kwargs=command_kwargs,
        raise_on_error=True,
    )
    return True


@shared_task(
    name="endoreg_db.idle_active_learning_tick",
    acks_late=False,
    time_limit=60 * 30,
    soft_time_limit=60 * 25,
)
def run_idle_active_learning_tick_task() -> list[dict[str, Any]]:
    """Gate, plan and queue at most one idle retraining run; never promotes models."""
    from dataclasses import asdict

    from endoreg_db.services.jobs.idle_active_learning import (
        run_idle_active_learning_tick,
    )

    return [
        {**asdict(outcome), "decision": outcome.decision.value}
        for outcome in run_idle_active_learning_tick()
    ]


def _run_report_task(
    task: Task[[str], bool],
    job_id: str,
    run: Callable[[str], bool],
) -> bool:
    from django.db import DatabaseError
    from endoreg_db.services.jobs.error_handling import retry_database_operation
    from endoreg_db.services.reports.import_fencing import ReportImportBusyError

    try:
        return run(str(job_id))
    except ReportImportBusyError as exc:
        raise task.retry(exc=exc, countdown=60, max_retries=None) from exc
    except DatabaseError as exc:
        retry_database_operation(
            retry=task.retry,
            error=exc,
            retries=task.request.retries,
            job_name="report_import",
            subject_id=job_id,
        )


@shared_task(
    name="endoreg_db.report_llm_reimport",
    bind=True,
    max_retries=None,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
    time_limit=60 * 60 * 6,
    soft_time_limit=60 * 60 * 5,
)
def run_report_llm_reimport_task(_task: Task[[str], bool], job_id: str) -> bool:
    from endoreg_db.services.jobs.report_llm_jobs import _run_report_llm_reimport_job

    return _run_report_task(_task, job_id, _run_report_llm_reimport_job)


@shared_task(
    name="endoreg_db.report_llm_import",
    bind=True,
    max_retries=None,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
    time_limit=60 * 60 * 6,
    soft_time_limit=60 * 60 * 5,
)
def run_report_llm_import_task(_task: Task[[str], bool], job_id: str) -> bool:
    from endoreg_db.services.jobs.report_llm_jobs import _run_report_llm_import_job

    return _run_report_task(_task, job_id, _run_report_llm_import_job)


@shared_task(
    name="endoreg_db.process_upload_job",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
)
def process_upload_job(_task: Task[[str], bool], job_id: str) -> bool:
    from endoreg_db.services.hub.ingest import process_upload_job as _process_upload_job

    return _process_upload_job(str(job_id))


@shared_task(
    name="endoreg_db.retry_due_upload_jobs",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
)
def retry_due_upload_jobs_task(_task: Task[[], dict[str, int]]) -> dict[str, int]:
    from endoreg_db.services.hub.import_monitoring import (
        dispatch_due_upload_job_retries,
    )
    from endoreg_db.services.jobs.heavy_jobs import HeavyJobKind, queue_for_job_kind

    queue = queue_for_job_kind(HeavyJobKind.PIPELINE_INGEST)
    result = dispatch_due_upload_job_retries(
        dispatcher=process_upload_job,
        queue=queue,
    )
    return {
        "due_count": result.due_count,
        "dispatched_count": result.dispatched_count,
        "failed_count": result.failed_count,
    }


@shared_task(
    name="endoreg_db.cleanup_media_sources",
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
)
def cleanup_media_sources_task() -> dict[str, int]:
    """Serialize recurring cleanup and preserve scan progress across workers."""
    from endoreg_db.utils.file_operations import advisory_file_lock
    from endoreg_db.utils.paths import get_runtime_paths

    with advisory_file_lock(
        lock_path=get_runtime_paths().manifest_dir / ".periodic_media_cleanup.lock",
        timeout_seconds=0,
    ):
        return _cleanup_media_sources()


def _cleanup_media_sources() -> dict[str, int]:
    """Revisit recorded cleanup work under the existing operator apply gate."""
    import logging
    from django.db.models import Q
    from endoreg_db.config.env import (
        staging_cleanup_grace_seconds,
        upload_job_source_reaper_apply_enabled,
    )
    from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
    from endoreg_db.models.media.video.video_file import VideoFile
    from endoreg_db.schemas.processed_video_cleanup import PeriodicMediaCleanupCursor
    from endoreg_db.services.hub.cleanup import run_upload_job_source_reaper
    from endoreg_db.services.hub.upload_staging_orphans import (
        run_upload_staging_orphan_cleanup,
    )
    from endoreg_db.services.runtime.transient_artifact_cleanup import (
        run_transient_artifact_cleanup,
    )
    from endoreg_db.services.video_storage.generation_cleanup import (
        cleanup_processed_video_generations,
        cleanup_superseded_hls,
    )
    from endoreg_db.utils.structured_logging import emit_structured_event
    from endoreg_db.utils.file_operations import atomic_write_file
    from endoreg_db.utils.paths import get_runtime_paths

    cursor_path = get_runtime_paths().manifest_dir / "periodic_media_cleanup.json"
    cursor = (
        PeriodicMediaCleanupCursor.model_validate_json(cursor_path.read_bytes())
        if cursor_path.exists()
        else PeriodicMediaCleanupCursor()
    )
    apply = upload_job_source_reaper_apply_enabled()
    sources = run_upload_job_source_reaper(apply=apply, limit=25)
    grace_seconds = staging_cleanup_grace_seconds()
    counts = {
        "sources_cleaned": sources.cleaned,
        "source_bytes_freed": sources.freed_bytes,
        "orphaned_upload_dirs_cleaned": 0,
        "orphaned_upload_bytes_freed": 0,
        "orphaned_upload_bytes_reclaimable": 0,
        "transient_artifacts_cleaned": 0,
        "transient_bytes_freed": 0,
        "transient_bytes_reclaimable": 0,
        "staging_cleanup_failures": 0,
        "generations_cleaned": 0,
        "generations_pending": 0,
        "generation_failures": 0,
        "hls_artifacts_cleaned": 0,
        "hls_artifacts_pending": 0,
    }
    # A failing staging scan must not stop generation cleanup below.
    try:
        orphans = run_upload_staging_orphan_cleanup(
            apply=apply, grace_seconds=grace_seconds, limit=25
        )
        counts["orphaned_upload_dirs_cleaned"] = orphans.deleted_count
        counts["orphaned_upload_bytes_freed"] = orphans.freed_bytes
        counts["orphaned_upload_bytes_reclaimable"] = orphans.reclaimable_bytes
    except OSError as exc:
        counts["staging_cleanup_failures"] += 1
        emit_structured_event(
            logging.getLogger(__name__),
            "upload_staging_orphan_cleanup_failed",
            level=logging.ERROR,
            error_type=type(exc).__name__,
        )
    try:
        transients = run_transient_artifact_cleanup(
            apply=apply, grace_seconds=grace_seconds, limit=25
        )
        counts["transient_artifacts_cleaned"] = transients.deleted_count
        counts["transient_bytes_freed"] = transients.freed_bytes
        counts["transient_bytes_reclaimable"] = transients.reclaimable_bytes
    except OSError as exc:
        counts["staging_cleanup_failures"] += 1
        emit_structured_event(
            logging.getLogger(__name__),
            "transient_artifact_cleanup_failed",
            level=logging.ERROR,
            error_type=type(exc).__name__,
        )
    candidates = (
        VideoFile.objects.filter(
            (
                Q(meta__processed_generation_cleanup__isnull=False)
                & ~Q(meta__processed_generation_cleanup=[])
            )
            | Q(
                pk__in=VideoHlsArtifact.objects.filter(
                    status__in=["superseded", "failed"]
                ).values("video_id")
            )
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    # Progress survives process recycling; deletion revalidates every candidate.
    video_ids = list(candidates.filter(pk__gt=cursor.video_id)[:25])
    video_ids = video_ids or list(candidates[:25])
    for video_id in video_ids:
        try:
            derivatives = cleanup_superseded_hls(video_id, apply=apply)
            counts["hls_artifacts_cleaned"] += derivatives.cleaned
            counts["hls_artifacts_pending"] += derivatives.pending
            emit_structured_event(
                logging.getLogger(__name__),
                "periodic_hls_cleanup",
                apply=apply,
                **derivatives.model_dump(),
            )
            result = cleanup_processed_video_generations(video_id, apply=apply)
        except (OSError, ValueError, RuntimeError) as exc:
            counts["generation_failures"] += 1
            emit_structured_event(
                logging.getLogger(__name__),
                "periodic_generation_cleanup_failed",
                video_id=video_id,
                error_type=type(exc).__name__,
            )
        else:
            counts["generations_cleaned"] += result.cleaned
            counts["generations_pending"] += result.pending
            emit_structured_event(
                logging.getLogger(__name__),
                "periodic_generation_cleanup",
                apply=apply,
                **result.model_dump(),
            )
    atomic_write_file(
        destination=cursor_path,
        content=[
            PeriodicMediaCleanupCursor(video_id=video_ids[-1] if video_ids else 0)
            .model_dump_json()
            .encode("utf-8")
        ],
        file_mode=0o600,
    )
    return counts


@shared_task(
    name="endoreg_db.retry_due_model_training_runs",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
)
def retry_due_model_training_runs_task(_task: Task[[], int]) -> int:
    from time import monotonic

    from endoreg_db.services.jobs import training_metrics
    from django.conf import settings

    from endoreg_db.services.jobs.model_training_jobs import (
        _mark_lost_model_training_runs,
        dispatch_due_model_training_retries,
        reconcile_model_training_artifacts,
    )

    started = monotonic()
    _mark_lost_model_training_runs()
    dispatched = dispatch_due_model_training_retries()
    if getattr(settings, "MODEL_TRAINING_SHARED_ARTIFACTS", True):
        reconcile_model_training_artifacts()
    training_metrics.record(monotonic() - started)
    return dispatched


@shared_task(
    name="endoreg_db.refresh_audit_ledger_integrity_status",
    bind=True,
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
)
def refresh_audit_ledger_integrity_status_task(
    _task: Task[[], dict[str, Any]],
) -> dict[str, Any]:
    from endoreg_db.services.audit.integrity import (
        refresh_audit_ledger_integrity_status_once,
    )

    return refresh_audit_ledger_integrity_status_once()


@shared_task(
    name="endoreg_db.run_media_recovery",
    acks_late=True,
    reject_on_worker_lost=True,
    track_started=True,
)
def run_media_recovery_task(run_id: str) -> str:
    """Fence worker failures and return only a non-sensitive state token."""
    import logging
    from uuid import UUID, uuid4

    from endoreg_db.services.media.recovery.runs import mark_worker_failure, run_worker

    identifier = UUID(run_id)
    token = uuid4()
    try:
        return run_worker(identifier, token)
    except Exception as exc:
        mark_worker_failure(identifier, token)
        logging.getLogger(__name__).error(
            "Media recovery worker failed run=%s error_type=%s",
            identifier,
            type(exc).__name__,
        )
        return "failed"


@shared_task(
    name="endoreg_db.recover_stale_media_recovery",
    acks_late=True,
    reject_on_worker_lost=True,
)
def recover_stale_media_recovery_task() -> int:
    from endoreg_db.services.media.recovery.runs import recover_stale_runs

    return recover_stale_runs()


@shared_task(
    name="endoreg_db.recover_stale_hls_dispatches",
    acks_late=True,
    reject_on_worker_lost=True,
)
def recover_stale_hls_dispatches_task() -> dict[str, int]:
    from endoreg_db.services.streaming.hls_media import recover_stale_hls_dispatches

    return recover_stale_hls_dispatches()
