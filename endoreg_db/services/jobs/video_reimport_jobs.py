# pyright: reportPrivateUsage=false, reportUnusedFunction=false, reportMissingTypeStubs=false
from __future__ import annotations

import logging
import uuid
from collections.abc import Mapping
from contextlib import ExitStack, nullcontext
from datetime import timedelta
from typing import Any, Literal, cast

from django.conf import settings
from django.db import DatabaseError, transaction
from django.db.models import Q
from kombu.exceptions import OperationalError
from lx_dtypes.models.contracts.json_types import JsonValue
from lx_dtypes.models.contracts.video_reimport import (
    VideoRecoveryReimportPayload,
    VideoReimportDispatchResult,
    VideoReimportHistoryConfig,
    VideoReimportJobMode,
    VideoReimportJsonValue,
    dump_video_reimport_request_payload,
    validate_video_reimport_request_payload,
    video_reimport_json_safe_dict,
)
from pydantic import Field

from endoreg_db.config.env import (
    env_choice,
    env_int,
    get_celery_broker_url,
    get_celery_ffmpeg_media_queue,
)
from endoreg_db.exceptions import MediaOperationDeferred
from endoreg_db.import_files.context.file_lock import file_lock
from endoreg_db.models.administration.ai.ai_model import AiModel
from endoreg_db.models.hub.outbound_hub_transfer_job import OutboundHubTransferJob
from endoreg_db.models.hub.upload_job import UploadJob
from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.media.video.video_processing import VideoProcessingHistory
from endoreg_db.models.metadata.model_meta import ModelMeta
from endoreg_db.models.metadata.sensitive_meta import SensitiveMeta
from endoreg_db.models.state.video import VideoState
from endoreg_db.services.hub.upload_job_import_lease import UploadJobImportLeaseBusy
from endoreg_db.services.hub.upload_job_state_machine import (
    transition_reimport_upload_jobs,
)
from endoreg_db.services.jobs.error_handling import is_insufficient_storage
from endoreg_db.services.jobs.heavy_jobs import (
    HeavyJobKind,
    ensure_secure_transport_for_job_kind,
    queue_for_job_kind,
)
from endoreg_db.services.jobs.processing_history import (
    set_history_task_id as _set_history_task_id,
)
from endoreg_db.services.jobs.stale_recovery import (
    recover_stale_video_processing_history,
)
from endoreg_db.services.jobs.timeouts import is_processing_timeout
from endoreg_db.services.jobs.video_reimport_budget import (
    MAX_REIMPORT_SOFT_SECONDS,
    REIMPORT_CLEANUP_SECONDS,
    video_reimport_budget,
)
from endoreg_db.services.media.operation_gate import defer_if_video_media_busy
from endoreg_db.services.media.state import update_media_state
from endoreg_db.services.streaming.hls_media import get_ready_hls_artifact
from endoreg_db.services.video_files.direct_import import VideoImportService
from endoreg_db.services.video_files.frames import initialize_video_frames
from endoreg_db.services.video_files.metadata import (
    initialize_video_specs as initialize_video_file_specs,
)
from endoreg_db.services.video_files.state import get_or_create_video_state
from endoreg_db.services.video_files.temporal_inference import (
    TemporalInferenceConfigError,
    dispatch_video_temporal_inference,
    extract_temporal_options,
)
from endoreg_db.utils.api_urls import endoreg_api_path
from endoreg_db.utils.hashs import get_file_hash
from endoreg_db.utils.profiling import profiled_function
from endoreg_db.utils.storage import ensure_local_file
from endoreg_db.utils.structured_logging import hash_identifier

logger = logging.getLogger(__name__)


class _VideoReimportHistoryConfig(VideoReimportHistoryConfig):
    """Local admission snapshot for a missing canonical generation."""

    missing_processed_generation: str | None = Field(
        default=None, pattern=r"^[a-f0-9]{64}$"
    )


class _MissingGenerationChanged(RuntimeError):
    pass


def _missing_processed_generation(video: VideoFile) -> str | None:
    from endoreg_db.services.hub.deployment import (
        hub_mode_enabled,
        local_study_server_mode_enabled,
    )
    from endoreg_db.services.media.recovery.video_actions import (
        processed_generation_is_missing,
    )

    if hub_mode_enabled() or local_study_server_mode_enabled():
        return None
    if not video.raw_video_hash or not processed_generation_is_missing(video):
        return None
    if not (video.raw_file.name and video.raw_file.storage.exists(video.raw_file.name)):
        return None
    if (
        OutboundHubTransferJob.objects.filter(video_file=video)
        .exclude(
            local_status__in=(
                OutboundHubTransferJob.LocalStatus.COMPLETED,
                OutboundHubTransferJob.LocalStatus.FAILED,
            )
        )
        .exists()
    ):
        return None
    if _video_has_integrity_loss(video):
        detail = (video.meta or {}).get("integrity_error")
        if not isinstance(detail, str) or not (
            detail.startswith("processed file missing: ")
            or detail == "validated video has no canonical processed-file reference"
        ):
            return None
    return hash_identifier(
        (
            video.raw_video_hash,
            video.processed_video_hash,
            video.processed_file.name,
        )
    )


DEFAULT_SEGMENTATION_MODEL_NAME = "image_multilabel_classification_colonoscopy_default"
INACTIVE_UPLOAD_JOB_STATUSES = {
    UploadJob.Status.ERROR,
    UploadJob.Status.LOST,
}
VIDEO_UPLOAD_JOB_CONTENT_TYPE_QUERY = Q(content_type__startswith="video/") | Q(
    content_type=""
)
ACTIVE_REIMPORT_STATUSES = (
    VideoProcessingHistory.STATUS_PENDING,
    VideoProcessingHistory.STATUS_RUNNING,
)
RESERVATION_CREATED = "created"
RESERVATION_ALREADY_QUEUED = "already_queued"
RESERVATION_BUSY = "busy"
DEFAULT_VIDEO_REIMPORT_JOB_MODE: VideoReimportJobMode = "celery"
VIDEO_REIMPORT_JOB_MODES: tuple[VideoReimportJobMode, ...] = ("celery", "inline")
DEFAULT_VIDEO_REIMPORT_DISPATCH_DELAY_SECONDS = 0


def get_video_reimport_job_mode() -> VideoReimportJobMode:
    broker_url = str(
        getattr(settings, "CELERY_BROKER_URL", None) or get_celery_broker_url() or ""
    ).strip()
    default_mode: VideoReimportJobMode = DEFAULT_VIDEO_REIMPORT_JOB_MODE
    if bool(getattr(settings, "CELERY_TASK_ALWAYS_EAGER", False)) or not broker_url:
        default_mode = "inline"
    return env_choice(
        "VIDEO_REIMPORT_JOB_MODE",
        VIDEO_REIMPORT_JOB_MODES,
        default_mode,
    )


def get_video_reimport_dispatch_delay_seconds() -> int:
    return env_int(
        "VIDEO_REIMPORT_DISPATCH_DELAY_SECONDS",
        DEFAULT_VIDEO_REIMPORT_DISPATCH_DELAY_SECONDS,
        minimum=0,
    )


def _as_bool(value: Any, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _config_from_payload(
    payload: Mapping[str, VideoReimportJsonValue], *, queue: str
) -> _VideoReimportHistoryConfig:
    request_payload = validate_video_reimport_request_payload(payload)
    safe_payload = dump_video_reimport_request_payload(request_payload)
    return _VideoReimportHistoryConfig(
        queue=queue,
        refresh_predictions=_as_bool(
            safe_payload.get("refresh_predictions"),
            default=True,
        ),
        prediction_payload=dict(safe_payload),
    )


def _config_from_history(
    history: VideoProcessingHistory | None,
) -> _VideoReimportHistoryConfig | None:
    if history is None:
        return None
    try:
        return _VideoReimportHistoryConfig.model_validate(history.config)
    except Exception:
        logger.warning(
            "VideoProcessingHistory %s does not contain a valid video reimport config.",
            history.pk,
        )
        return None


def _resolve_prediction_model_meta(payload: dict[str, Any]) -> ModelMeta:
    model_meta_id = payload.get("model_meta_id")
    if model_meta_id not in (None, ""):
        return ModelMeta.objects.select_related("model", "labelset").get(
            pk=int(str(model_meta_id))
        )

    model_name = str(
        payload.get("model_name") or DEFAULT_SEGMENTATION_MODEL_NAME
    ).strip()
    model_meta_version = payload.get("model_meta_version")
    ai_model = AiModel.objects.get(name=model_name)
    if model_meta_version not in (None, ""):
        return ai_model.metadata_versions.select_related("model", "labelset").get(
            version=str(model_meta_version)
        )
    return ai_model.get_latest_version()


def _reimport_upload_job_queryset(video: VideoFile):
    queryset = UploadJob.objects.filter(content_hash=video.raw_video_hash).filter(
        VIDEO_UPLOAD_JOB_CONTENT_TYPE_QUERY
    )
    center_id = getattr(video, "center_id", None)
    if center_id is None:
        center = getattr(video, "center", None)
        center_id = getattr(center, "pk", None) or getattr(center, "id", None)
    if center_id is not None:
        queryset = queryset.filter(source_center_id=center_id)
    return queryset


def _select_reimport_upload_jobs(video: VideoFile) -> list[UploadJob]:
    selected_by_scope: dict[tuple[int | None, str], UploadJob] = {}
    total_count = 0
    queryset = (
        _reimport_upload_job_queryset(video)
        .select_for_update()
        .order_by("source_center_id", "content_type", "-updated_at", "-created_at")
    )
    for upload_job in queryset:
        total_count += 1
        source_center = upload_job.source_center
        scope = (
            int(source_center.pk) if source_center is not None else None,
            upload_job.content_type or "",
        )
        selected_job = selected_by_scope.get(scope)
        if selected_job is None:
            selected_by_scope[scope] = upload_job
            continue
        if (
            selected_job.status in INACTIVE_UPLOAD_JOB_STATUSES
            and upload_job.status not in INACTIVE_UPLOAD_JOB_STATUSES
        ):
            selected_by_scope[scope] = upload_job

    selected_jobs = list(selected_by_scope.values())
    skipped_count = total_count - len(selected_jobs)
    if skipped_count > 0:
        logger.info(
            "Skipped %d duplicate inactive UploadJob row(s) for video %s "
            "during re-import state update",
            skipped_count,
            video.raw_video_hash,
        )
    return selected_jobs


def _update_reimport_upload_jobs(
    video: VideoFile,
    *,
    status: UploadJob.Status,
    error_detail: str = "",
    sensitive_meta_id: int | None = None,
) -> int:
    with transaction.atomic():
        return transition_reimport_upload_jobs(
            _select_reimport_upload_jobs(video),
            status=status,
            error_detail=error_detail,
            sensitive_meta_id=sensitive_meta_id,
            published_media_id=video.pk,
        )


def _reset_reimport_state(
    video: VideoFile, *, recovery: VideoRecoveryReimportPayload | None = None
) -> int:
    if recovery is not None:
        video.refresh_from_db(from_queryset=VideoFile.objects.select_for_update())
    if _video_has_integrity_loss(video):
        raise RuntimeError(
            "Video is marked lost by media integrity and cannot be re-imported."
        )

    if recovery is not None and video.sensitive_meta_id not in {
        None,
        recovery.previous_sensitive_meta_id,
    }:
        raise RuntimeError("The video identity changed after recovery was queued.")

    get_state = getattr(video, "get_or_create_state", None)
    if callable(get_state):
        state = cast(VideoState, get_state())
        locked_state = VideoState.objects.select_for_update().get(pk=state.pk)
        # A processing failure is retryable when the durable integrity marker is
        # absent. Revoke every derived release flag before the new attempt; the
        # prior processing history, audit ledger, and quality metrics remain rows.
        update_media_state(locked_state, changes={"processing_error": False})
        locked_state.mark_processing_not_started()
        video.state = locked_state

    old_meta_id = video.sensitive_meta_id
    if old_meta_id is not None:
        video.sensitive_meta = None
        video.save(update_fields=["sensitive_meta"])
        if recovery is None:
            SensitiveMeta.objects.filter(id=old_meta_id).delete()
            logger.info("Deleted old SensitiveMeta %s", old_meta_id)

    reset_count = _update_reimport_upload_jobs(
        video,
        status=UploadJob.Status.PROCESSING,
        error_detail="",
    )
    logger.info(
        "Reset %d UploadJob row(s) to processing for video %s",
        reset_count,
        video.raw_video_hash,
    )

    logger.info("Re-initializing video specs for %s", video.raw_video_hash)
    initialize_video_file_specs(video)
    initialize_video_frames(video)
    return reset_count


def _mark_upload_jobs_anonymized(video: VideoFile) -> int:
    return _update_reimport_upload_jobs(
        video,
        status=UploadJob.Status.ANONYMIZED,
        error_detail="",
        sensitive_meta_id=video.sensitive_meta_id,
    )


def _mark_upload_jobs_error(video: VideoFile, error_detail: str) -> int:
    return _update_reimport_upload_jobs(
        video,
        status=UploadJob.Status.ERROR,
        error_detail=error_detail,
    )


def _mark_upload_jobs_lost(video: VideoFile, error_detail: str) -> int:
    return _update_reimport_upload_jobs(
        video,
        status=UploadJob.Status.LOST,
        error_detail=error_detail,
    )


def _finalize_reimport_storage_failure(
    video: VideoFile | None,
    history: VideoProcessingHistory | None,
) -> None:
    """Keep a usable published generation normal while recording failed work."""
    with transaction.atomic():
        if video is not None:
            current_video = VideoFile.objects.select_for_update().get(pk=video.pk)
            state = get_or_create_video_state(current_video)
            state = VideoState.objects.select_for_update().get(pk=state.pk)
            ready = False
            if not _video_has_integrity_loss(current_video):
                try:
                    get_ready_hls_artifact(video=current_video)
                except (VideoHlsArtifact.DoesNotExist, FileNotFoundError):
                    ready = False
                else:
                    ready = True
            if ready:
                update_media_state(
                    state,
                    changes={
                        "processing_error": False,
                        "processing_started": False,
                        "was_created": False,
                        "anonymized": True,
                    },
                )
                _mark_upload_jobs_anonymized(current_video)
            else:
                state.mark_processing_failed()
                _mark_upload_jobs_error(current_video, "insufficient_storage")
        _mark_history_failure(history, "insufficient_storage")


def _video_has_integrity_loss(video: VideoFile) -> bool:
    video_meta: object | None = getattr(video, "meta", None)
    if not isinstance(video_meta, dict):
        video_meta = {}
    video_meta_dict = cast(dict[str, object], video_meta)
    return video_meta_dict.get("integrity_status") == "lost"


def _dispatch_prediction_refresh(
    video: VideoFile,
    payload: dict[str, Any],
) -> dict[str, Any]:
    model_meta = _resolve_prediction_model_meta(payload)
    test_run = _as_bool(payload.get("test_run"), default=False)
    try:
        n_test_frames = int(payload.get("n_test_frames") or 10)
    except (TypeError, ValueError) as exc:
        raise TemporalInferenceConfigError("n_test_frames must be an integer.") from exc

    dispatch_result = dispatch_video_temporal_inference(
        video_id=video.pk,
        model_meta_id=model_meta.pk,
        replace_prediction_segments=True,
        delete_frames_after=_as_bool(payload.get("delete_frames_after"), default=True),
        ocr_frame_fraction=0.001,
        ocr_cap=10,
        temporal_options=extract_temporal_options(payload),
        test_run=test_run,
        n_test_frames=n_test_frames,
    )
    payload = dispatch_result.to_dict()
    payload["queued"] = dispatch_result.status in {
        "queued",
        "already_queued",
        "completed",
    }
    return payload


def _is_video_reimport_history(history: VideoProcessingHistory) -> bool:
    return _config_from_history(history) is not None


def _active_reprocessing_histories(video: VideoFile):
    return VideoProcessingHistory.objects.filter(
        video=video,
        operation=VideoProcessingHistory.OPERATION_REPROCESSING,
        status__in=ACTIVE_REIMPORT_STATUSES,
    ).order_by("created_at")


def _reserve_reimport_history(
    *,
    video: VideoFile,
    task_id: str,
    config: _VideoReimportHistoryConfig,
) -> tuple[VideoProcessingHistory, str]:
    with transaction.atomic():
        locked_video = VideoFile.objects.select_for_update().get(pk=video.pk)
        active_histories = _active_reprocessing_histories(
            locked_video
        ).select_for_update()
        for history in active_histories:
            if _is_video_reimport_history(history):
                if recover_stale_video_processing_history(
                    history,
                    job_name="video re-import",
                    protect_running=True,
                    stale_timeout=timedelta(
                        seconds=MAX_REIMPORT_SOFT_SECONDS
                        + REIMPORT_CLEANUP_SECONDS
                        + 3600
                    ),
                ):
                    continue
                return history, RESERVATION_ALREADY_QUEUED
            return history, RESERVATION_BUSY

        history = VideoProcessingHistory.objects.create(
            video=locked_video,
            operation=VideoProcessingHistory.OPERATION_REPROCESSING,
            status=VideoProcessingHistory.STATUS_PENDING,
            task_id=task_id,
            config=config.model_dump(mode="json", exclude_none=True),
        )
        return history, RESERVATION_CREATED


def _get_processing_history(
    history_id: int | None,
) -> VideoProcessingHistory | None:
    if history_id is None:
        return None
    try:
        return VideoProcessingHistory.objects.get(pk=history_id)
    except VideoProcessingHistory.DoesNotExist:
        logger.warning("VideoProcessingHistory %s not found.", history_id)
        return None


def _job_dispatch_result(
    *,
    task_id: str,
    mode: VideoReimportJobMode,
    status: Literal["queued", "already_queued", "busy", "completed", "failed", "lost"],
    video_id: int,
    queue: str,
    history_id: int | None = None,
    message: str | None = None,
    reason: str | None = None,
    prediction_refresh: dict[str, VideoReimportJsonValue] | None = None,
) -> VideoReimportDispatchResult:
    return VideoReimportDispatchResult(
        task_id=task_id,
        mode=mode,
        status=status,
        video_id=int(video_id),
        queue=queue,
        history_id=history_id,
        poll_url=endoreg_api_path(f"media/videos/{int(video_id)}/processing-history/"),
        message=message,
        reason=reason,
        prediction_refresh=prediction_refresh,
    )


def _mark_history_failure(
    history: VideoProcessingHistory | None,
    error_detail: str,
) -> None:
    if history is not None:
        history.mark_failure(error_detail)


def _prediction_refresh_payload(
    *,
    status: Literal["skipped", "not_queued", "failed"],
    queued: bool,
    **extra: VideoReimportJsonValue,
) -> dict[str, VideoReimportJsonValue]:
    payload: dict[str, VideoReimportJsonValue] = {"status": status, "queued": queued}
    payload.update(extra)
    return payload


def _run_prediction_refresh(
    *,
    video: VideoFile,
    config: VideoReimportHistoryConfig,
) -> dict[str, VideoReimportJsonValue]:
    if not config.refresh_predictions:
        return _prediction_refresh_payload(
            status="skipped",
            queued=False,
            reason="disabled",
        )
    try:
        raw_result = _dispatch_prediction_refresh(
            video, dict(config.prediction_payload)
        )
        return video_reimport_json_safe_dict(raw_result)
    except (
        AiModel.DoesNotExist,
        ModelMeta.DoesNotExist,
        TemporalInferenceConfigError,
        ValueError,
    ) as exc:
        logger.warning(
            "Video re-import completed but prediction refresh was not queued: video=%s",
            video.pk,
        )
        return _prediction_refresh_payload(
            status="not_queued", queued=False, error=str(exc)
        )
    except Exception as exc:
        logger.exception(
            "Video re-import completed but prediction dispatch failed: video=%s",
            video.pk,
        )
        return _prediction_refresh_payload(
            status="failed", queued=False, error=str(exc)
        )


def _regenerate_reimport_hls_artifacts(
    video: VideoFile,
) -> dict[str, VideoReimportJsonValue]:
    """
    Rebuild processed HLS from the freshly committed encrypted processed_file.

    The HLS service streams through the FieldFile storage API, so encrypted
    storage is the only durable source and plaintext is confined to ffmpeg pipes.
    """
    try:
        video_id = int(video.pk)
    except (TypeError, ValueError) as exc:
        raise ValueError("Cannot regenerate HLS for an unsaved video.") from exc

    try:
        from endoreg_db.services.streaming.hls_media import (
            hls_result_is_ready,
            materialize_video_hls,
        )

        result = materialize_video_hls(
            video_id,
            artifact_kind="processed",
            force=True,
        )
    except FileNotFoundError as exc:
        raise RuntimeError(
            "Processed HLS source is missing after video re-import."
        ) from exc

    if not hls_result_is_ready(result.status):
        raise RuntimeError(
            f"Processed HLS is not ready after video re-import: {result.status}"
        )
    payload = video_reimport_json_safe_dict(
        cast(Mapping[str, JsonValue], result.as_dict())
    )
    logger.info(
        "Regenerated processed HLS after video re-import: video=%s status=%s key_id=%s",
        getattr(video, "raw_video_hash", video_id),
        payload.get("status"),
        payload.get("key_id"),
    )
    return payload


@profiled_function
def _run_video_reimport_job(
    video_id: int,
    *,
    history_id: int | None = None,
) -> bool:
    history = _get_processing_history(history_id)
    if history_id is not None and history is None:
        return False
    if history_id is None or history is None or history.config.get("recovery") is None:
        return _execute_video_reimport_job(video_id, history)

    with ExitStack() as stack:
        try:
            stack.enter_context(
                file_lock(f"video-recovery-{video_id}", timeout_seconds=0)
            )
        except TimeoutError as error:
            raise MediaOperationDeferred(
                "Recovery re-import is already running"
            ) from error
        history.refresh_from_db()
        if history.video.pk != video_id:
            raise ValueError("Recovery history does not belong to this video.")
        if history.status in {
            VideoProcessingHistory.STATUS_FAILURE,
            VideoProcessingHistory.STATUS_CANCELLED,
        }:
            return False
        return _execute_video_reimport_job(video_id, history, recovery_history=True)


def _record_reimport_failure(
    video_id: int,
    video: VideoFile | None,
    history: VideoProcessingHistory | None,
    recovery: VideoRecoveryReimportPayload | None,
    exc: Exception,
) -> None:
    if recovery is not None and isinstance(exc, UploadJobImportLeaseBusy):
        raise MediaOperationDeferred(
            "An active import owns the recovery source"
        ) from exc
    _restore_detached_recovery_metadata(video, recovery)
    if is_insufficient_storage(exc):
        # Source materialization and encrypted upload creation can fail
        # before the processing service enters its failure finalizer.
        # Persist all visible failure states together; retain valid media.
        _finalize_reimport_storage_failure(video, history)
        if recovery is not None:
            raise RuntimeError("insufficient_storage") from None
        logger.exception(
            "Insufficient storage during video re-import for video %s.",
            video_id,
        )
        return
    if is_processing_timeout(exc):
        error_detail = "processing_timeout"
    else:
        error_detail = (
            "recovery_reprocessing_failed" if recovery is not None else str(exc)
        )
    if video is not None:
        _mark_upload_jobs_error(video, error_detail)
    _mark_history_failure(history, error_detail)
    if recovery is not None:
        raise RuntimeError(error_detail) from None
    logger.exception(
        "Asynchronous video re-import failed for video %s: %s",
        video_id,
        exc,
    )


def _record_missing_reimport_source(
    video_id: int,
    video: VideoFile | None,
    history: VideoProcessingHistory | None,
    recovery: VideoRecoveryReimportPayload | None,
    exc: Exception,
) -> None:
    _restore_detached_recovery_metadata(video, recovery)
    error_detail = (
        "recovery_source_unavailable"
        if recovery is not None
        else f"Raw video source could not be materialized from storage. {exc}"
    )
    if video is not None:
        _mark_upload_jobs_lost(video, error_detail)
    _mark_history_failure(history, error_detail)
    if recovery is not None:
        raise FileNotFoundError(error_detail) from None
    logger.exception(
        "Raw source missing during asynchronous video re-import for %s.",
        video_id,
    )


def _reimport_config(
    history: VideoProcessingHistory | None, recovery_history: bool
) -> _VideoReimportHistoryConfig:
    stored_config = _config_from_history(history)
    if recovery_history:
        if stored_config is None or stored_config.recovery is None:
            raise RuntimeError("Invalid persisted recovery reimport configuration.")
    config = stored_config or _VideoReimportHistoryConfig(
        queue=get_celery_ffmpeg_media_queue(),
    )
    return config


def _execute_video_reimport_job(
    video_id: int,
    history: VideoProcessingHistory | None,
    *,
    recovery_history: bool = False,
) -> bool:
    if history is not None and history.status == VideoProcessingHistory.STATUS_SUCCESS:
        return True

    if history is not None:
        history.mark_running()
        defer_if_video_media_busy(video_id=int(video_id), history=history)

    video: VideoFile | None = None
    recovery: VideoRecoveryReimportPayload | None = None
    try:
        video = VideoFile.objects.select_related(
            "center",
            "processor",
            "video_meta__processor",
        ).get(pk=video_id)
        config = _reimport_config(history, recovery_history)
        recovery = config.recovery if recovery_history else None
        generation = (
            config.missing_processed_generation if recovery is not None else None
        )
        if (
            generation is not None
            and _missing_processed_generation(video) != generation
        ):
            raise _MissingGenerationChanged

        with ensure_local_file(video.raw_file) as raw_file_path:
            if (
                recovery is not None
                and get_file_hash(raw_file_path) != video.raw_video_hash
            ):
                raise ValueError(
                    "The retained raw source changed after recovery was queued."
                )
            reset_upload_jobs = 0
            owned_video = video

            def prepare_reimport() -> None:
                nonlocal reset_upload_jobs
                if generation is not None:
                    owned_video.refresh_from_db(
                        from_queryset=VideoFile.objects.select_for_update()
                    )
                    defer_if_video_media_busy(video_id=owned_video.pk)
                    if _missing_processed_generation(owned_video) != generation:
                        raise _MissingGenerationChanged
                    if _video_has_integrity_loss(owned_video):
                        meta = dict(owned_video.meta or {})
                        meta.pop("integrity_error", None)
                        meta.pop("integrity_status", None)
                        owned_video.meta = meta
                        owned_video.save(update_fields=["meta"])
                reset_upload_jobs = (
                    _reset_reimport_state(owned_video)
                    if recovery is None
                    else _reset_reimport_state(owned_video, recovery=recovery)
                )
                owned_video.refresh_from_db()

            logger.info(
                "Starting asynchronous VideoImportService re-anonymization for %s",
                video.raw_video_hash,
            )
            VideoImportService().reanonymize_existing_video(
                video,
                source_path=raw_file_path,
                prepare=prepare_reimport,
            )

        video.refresh_from_db()
        hls_refresh = _regenerate_reimport_hls_artifacts(video)
        completed_upload_jobs = _mark_upload_jobs_anonymized(video)
        prediction_refresh = _run_prediction_refresh(video=video, config=config)

        with transaction.atomic() if recovery is not None else nullcontext():
            if recovery is not None:
                _retire_recovery_metadata(video, recovery)
            if history is not None:
                output_file = getattr(
                    getattr(video, "processed_file", None), "name", ""
                )
                history.mark_success(
                    output_file=output_file,
                    details=(
                        "Video re-import completed: "
                        f"reset_upload_jobs={reset_upload_jobs}, "
                        f"completed_upload_jobs={completed_upload_jobs}, "
                        f"hls_status={hls_refresh.get('status')}, "
                        f"hls_key_id={hls_refresh.get('key_id')}, "
                        f"prediction_refresh_status={prediction_refresh.get('status')}"
                    ),
                )
        logger.info(
            "Video re-import completed successfully for %s",
            video.raw_video_hash,
        )
        return True
    except _MissingGenerationChanged:
        _mark_history_failure(history, "missing_processed_generation_changed")
        return False
    except MediaOperationDeferred:
        raise
    except FileNotFoundError as exc:
        _record_missing_reimport_source(video_id, video, history, recovery, exc)
        raise
    except Exception as exc:
        _record_reimport_failure(video_id, video, history, recovery, exc)
        raise


def _retire_recovery_metadata(
    video: VideoFile, recovery: VideoRecoveryReimportPayload
) -> None:
    from endoreg_db.services.media.recovery.video_actions import (
        retire_replaced_recovery_metadata,
    )

    previous_id = recovery.previous_sensitive_meta_id
    current = VideoFile.objects.select_for_update().get(pk=video.pk)
    if current.sensitive_meta_id is None or current.sensitive_meta_id == previous_id:
        raise RuntimeError("The recovery import has no newly published metadata.")
    if previous_id is not None:
        metadata = (
            SensitiveMeta.objects.select_for_update().filter(pk=previous_id).first()
        )
        if metadata is not None:
            retire_replaced_recovery_metadata(metadata)


def _restore_detached_recovery_metadata(
    video: VideoFile | None, recovery: VideoRecoveryReimportPayload | None
) -> None:
    if video is None or recovery is None or recovery.previous_sensitive_meta_id is None:
        return
    with transaction.atomic():
        current = VideoFile.objects.select_for_update().get(pk=video.pk)
        if current.sensitive_meta_id is not None:
            return
        previous = (
            SensitiveMeta.objects.select_for_update()
            .filter(pk=recovery.previous_sensitive_meta_id)
            .first()
        )
        if previous is not None:
            current.sensitive_meta = previous
            current.save(update_fields=["sensitive_meta"])


def _enqueue_reimport(
    video: VideoFile,
    history: VideoProcessingHistory,
    queue: str,
    *,
    recovery_dispatch: bool = False,
) -> str:
    from endoreg_db.tasks import run_video_reimport_task

    budget = video_reimport_budget(video.frame_count)
    ensure_secure_transport_for_job_kind(HeavyJobKind.VIDEO_REIMPORT)
    async_result = run_video_reimport_task.apply_async(
        args=(video.pk,),
        kwargs={"history_id": history.pk},
        queue=queue,
        routing_key=queue,
        countdown=get_video_reimport_dispatch_delay_seconds(),
        soft_time_limit=budget.soft_seconds,
        time_limit=budget.hard_seconds,
        **({"task_id": history.task_id} if recovery_dispatch else {}),
    )
    task_id = str(async_result.id)
    _set_history_task_id(history, task_id)
    return task_id


def _enqueue_committed_recovery_reimport(
    video: VideoFile, history: VideoProcessingHistory, queue: str
) -> None:
    try:
        _enqueue_reimport(video, history, queue, recovery_dispatch=True)
    except (DatabaseError, OSError, OperationalError, RuntimeError):
        history.mark_failure("recovery_dispatch_unavailable")
        logger.error("Recovery re-import dispatch failed for video %s.", video.pk)


def dispatch_missing_processed_generation(
    video_id: int,
) -> VideoReimportDispatchResult | None:
    """Reserve one unattended recovery attempt for a missing generation."""
    if get_video_reimport_job_mode() != "celery":
        return None
    with transaction.atomic():
        video = VideoFile.objects.select_for_update().get(pk=video_id)
        generation = _missing_processed_generation(video)
        if (
            generation is None
            or VideoProcessingHistory.objects.filter(
                video=video, config__missing_processed_generation=generation
            )
            .exclude(
                status=VideoProcessingHistory.STATUS_FAILURE,
                details="recovery_dispatch_unavailable",
            )
            .exists()
        ):
            return None
        return dispatch_video_reimport(
            video_id=video_id,
            payload={"refresh_predictions": False},
            recovery=VideoRecoveryReimportPayload(
                previous_sensitive_meta_id=video.sensitive_meta_id,
                hub_reimport_notice=OutboundHubTransferJob.objects.filter(
                    video_file=video,
                    local_status=OutboundHubTransferJob.LocalStatus.COMPLETED,
                    remote_transfer_status="applied",
                ).exists(),
            ),
            missing_processed_generation=generation,
        )


@profiled_function
def dispatch_video_reimport(
    *,
    video_id: int,
    payload: Any | None = None,
    recovery: VideoRecoveryReimportPayload | None = None,
    missing_processed_generation: str | None = None,
) -> VideoReimportDispatchResult:
    mode = get_video_reimport_job_mode()
    task_id = str(uuid.uuid4())
    ffmpeg_media_queue = queue_for_job_kind(HeavyJobKind.VIDEO_REIMPORT)
    config = _config_from_payload(payload or {}, queue=ffmpeg_media_queue)
    if missing_processed_generation is not None:
        if recovery is None:
            raise ValueError("Missing-generation recovery requires a recovery receipt.")
        config = _VideoReimportHistoryConfig.model_validate(
            {
                **config.model_dump(),
                "missing_processed_generation": missing_processed_generation,
            }
        )
    if recovery is not None:
        if mode != "celery":
            return _job_dispatch_result(
                task_id=task_id,
                mode=mode,
                status="failed",
                video_id=video_id,
                queue=ffmpeg_media_queue,
                reason="recovery_requires_background_worker",
            )
        config = config.model_copy(update={"recovery": recovery})
    video = VideoFile.objects.get(pk=video_id)
    history, reservation_status = _reserve_reimport_history(
        video=video,
        task_id=task_id,
        config=config,
    )

    if reservation_status == RESERVATION_BUSY:
        return _job_dispatch_result(
            task_id=history.task_id or "",
            mode=mode,
            status="busy",
            video_id=int(video_id),
            queue=ffmpeg_media_queue,
            history_id=history.pk,
            reason="media_busy",
            message="Another video media reprocessing job is already active.",
        )

    if reservation_status == RESERVATION_ALREADY_QUEUED:
        return _job_dispatch_result(
            task_id=history.task_id or "",
            mode=mode,
            status="already_queued",
            video_id=int(video_id),
            queue=ffmpeg_media_queue,
            history_id=history.pk,
            message="Video re-import is already queued or running.",
        )

    if recovery is not None:
        transaction.on_commit(
            lambda: _enqueue_committed_recovery_reimport(
                video, history, ffmpeg_media_queue
            )
        )
        return _job_dispatch_result(
            task_id=task_id,
            mode=mode,
            status="queued",
            video_id=video_id,
            queue=ffmpeg_media_queue,
            history_id=history.pk,
        )

    if mode == "inline":
        try:
            completed = _run_video_reimport_job(
                int(video_id),
                history_id=history.pk,
            )
        except FileNotFoundError as exc:
            return _job_dispatch_result(
                task_id=task_id,
                mode=mode,
                status="lost",
                video_id=int(video_id),
                queue=ffmpeg_media_queue,
                history_id=history.pk,
                reason=str(exc),
            )
        except Exception as exc:
            return _job_dispatch_result(
                task_id=task_id,
                mode=mode,
                status="failed",
                video_id=int(video_id),
                queue=ffmpeg_media_queue,
                history_id=history.pk,
                reason="insufficient_storage"
                if is_insufficient_storage(exc)
                else str(exc),
            )
        return _job_dispatch_result(
            task_id=task_id,
            mode=mode,
            status="completed" if completed else "failed",
            video_id=int(video_id),
            queue=ffmpeg_media_queue,
            history_id=history.pk,
        )

    try:
        task_id = _enqueue_reimport(video, history, ffmpeg_media_queue)
        return _job_dispatch_result(
            task_id=task_id,
            mode=mode,
            status="queued",
            video_id=int(video_id),
            queue=ffmpeg_media_queue,
            history_id=history.pk,
            message="Video re-import queued.",
        )
    except Exception as exc:
        logger.exception("Celery dispatch failed for video re-import %s.", video_id)
        history.mark_failure(str(exc))
        return _job_dispatch_result(
            task_id=task_id,
            mode=mode,
            status="failed",
            video_id=int(video_id),
            queue=ffmpeg_media_queue,
            history_id=history.pk,
            reason=str(exc),
        )


as_bool = _as_bool
dispatch_prediction_refresh = _dispatch_prediction_refresh
mark_upload_jobs_anonymized = _mark_upload_jobs_anonymized
mark_upload_jobs_error = _mark_upload_jobs_error
mark_upload_jobs_lost = _mark_upload_jobs_lost
regenerate_reimport_hls_artifacts = _regenerate_reimport_hls_artifacts
reset_reimport_state = _reset_reimport_state
video_has_integrity_loss = _video_has_integrity_loss
