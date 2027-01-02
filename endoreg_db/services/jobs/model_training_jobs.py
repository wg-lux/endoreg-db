# pyright: reportPrivateUsage=false, reportUnusedFunction=false, reportMissingTypeStubs=false
from __future__ import annotations

import json
import logging
import threading
import traceback
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import StringIO
from pathlib import Path
from typing import Any, TypedDict, cast
from uuid import UUID, uuid4

from django.conf import settings
from django.core.cache import cache
from django.core.management import call_command
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Now
from django.utils import timezone

from endoreg_db.models.aidataset.aidataset import AIDataSet, AIModelTrainingRun
from endoreg_db.models.label.label_video_segment.label_video_segment import (
    LabelVideoSegment,
)
from endoreg_db.models.media.frame.frame import Frame
from endoreg_db.schemas import (
    validate_ai_model_training_artifact_paths,
    validate_ai_model_training_command_kwargs,
    validate_ai_model_training_request_payload,
    validate_ai_model_training_result_payload,
)
from endoreg_db.services.datasets.training_selection import (
    training_annotation_querysets,
)
from endoreg_db.services.frames.training_images import validate_processed_training_frame
from endoreg_db.services.imports.lease import (
    LeaseHeartbeat,
    LeaseVerdict,
    heartbeat_interval,
    lease_phase,
    owns_live_lease,
    propose_lease_claim,
)
from endoreg_db.services.jobs import training_metrics
from endoreg_db.services.jobs.heavy_jobs import (
    HeavyJobKind,
    ensure_secure_transport_for_job_kind,
)
from endoreg_db.services.media.frame_intervals import (
    merge_half_open_frame_intervals as _merge_frame_intervals,
)
from endoreg_db.services.runtime.native_state_vocabulary import choice_tokens
from endoreg_db.services.runtime.status_writers import (
    StatusMachine,
    validate_status_transition,
)
from endoreg_db.utils.ai.multilabel_dataset_builder import (
    ANNOTATION_SOURCE_SCOPE_ALL,
    AnnotationSourceScope,
    normalize_annotation_source_scope,
)
from endoreg_db.utils.file_operations import (
    ensure_directory,
    safe_rmtree,
)
from endoreg_db.utils.hashs import get_file_hash
from endoreg_db.utils.rust_backend import decide_model_training_dispatch_retry

logger = logging.getLogger(__name__)

MODEL_TRAINING_TARGET_IMAGE_MULTILABEL = "image_multilabel"
MODEL_TRAINING_TARGET_PHI_REGION_DETECTOR = "phi_region_detector"
MODEL_TRAINING_SERVER_INSTANCE_ID = uuid4().hex
MODEL_TRAINING_LOST_TIMEOUT = timedelta(hours=25)
MODEL_TRAINING_DISPATCH_TIMEOUT = timedelta(minutes=10)
MODEL_TRAINING_LEASE_SECONDS = 30 * 60
_LEASE_EXPIRED = "Training ownership lease expired before completion."
DEFAULT_MODEL_TRAINING_STAGING_ROOT = Path("/mnt/fast-nvme-cache/endoreg-training")


def _validated_model_training_run_updates(
    updates: Mapping[str, Any],
) -> dict[str, Any]:
    """Canonicalize JSONField values before a direct queryset update.

    QuerySet.update() intentionally bypasses AIModelTrainingRun.clean()/save().
    Keep the asynchronous worker's atomic status updates while applying the same
    persisted-JSON contracts whenever one of the model's JSON fields is present.
    """
    normalized = dict(updates)
    if "request_payload" in normalized:
        normalized["request_payload"] = validate_ai_model_training_request_payload(
            normalized["request_payload"]
        )
    if "command_kwargs" in normalized:
        normalized["command_kwargs"] = validate_ai_model_training_command_kwargs(
            normalized["command_kwargs"]
        )
    if "result" in normalized:
        normalized["result"] = validate_ai_model_training_result_payload(
            normalized["result"]
        )
    if "artifact_paths" in normalized:
        normalized["artifact_paths"] = validate_ai_model_training_artifact_paths(
            normalized["artifact_paths"]
        )
    return normalized


def _update_model_training_run(run_uuid: UUID, **updates: Any) -> int:
    normalized = _validated_model_training_run_updates(updates)
    return AIModelTrainingRun.objects.filter(run_id=run_uuid).update(**normalized)


def _validate_model_training_status_transition(
    *,
    current_status: str,
    target_status: str,
) -> None:
    statuses = choice_tokens(AIModelTrainingRun.STATUS_CHOICES)
    for status in (current_status, target_status):
        if status not in statuses:
            raise ValueError(f"unknown model-training status: {status}")
    kind = "non-idempotent" if current_status == target_status else "invalid"
    validate_status_transition(
        StatusMachine.MODEL_TRAINING_RUN,
        current_status,
        target_status,
        error_message=f"{kind} model-training status transition: {current_status} -> {target_status}",
    )


@dataclass(frozen=True)
class ModelTrainingFence:
    run_id: UUID
    attempt_id: UUID
    owner_id: str
    fencing_token: int
    command_kwargs: dict[str, Any]


def _model_training_database_now(run_uuid: UUID) -> datetime:
    value = (
        AIModelTrainingRun.objects.filter(run_id=run_uuid)
        .annotate(database_now=Now())
        .values_list("database_now", flat=True)
        .get()
    )
    if not isinstance(value, datetime):
        raise RuntimeError("database did not return a training lease timestamp")
    return value


def _claim_model_training_run(
    run_uuid: UUID,
    *,
    lease_seconds: int = MODEL_TRAINING_LEASE_SECONDS,
) -> ModelTrainingFence | None:
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be positive")
    owner_id = uuid4().hex
    attempt_id = uuid4()
    with transaction.atomic():
        run = AIModelTrainingRun.objects.select_for_update().get(run_id=run_uuid)
        now = _model_training_database_now(run_uuid)
        # Only reconciliation may recover expired leases and release delayed retries.
        if run.status != AIModelTrainingRun.STATUS_QUEUED:
            return None
        _, next_fence = propose_lease_claim(
            run.owner_id, run.fencing_token, run.lease_expires_at, now
        )
        if next_fence is None:
            return None
        _validate_model_training_status_transition(
            current_status=run.status,
            target_status=AIModelTrainingRun.STATUS_RUNNING,
        )
        run.status = AIModelTrainingRun.STATUS_RUNNING
        run.attempt_id = attempt_id
        run.owner_id = owner_id
        run.fencing_token = next_fence
        run.heartbeat_at = now
        run.lease_expires_at = now + timedelta(seconds=lease_seconds)
        run.started_at = now
        run.finished_at = None
        run.next_retry_at = None
        run.dispatch_error = ""
        run.server_instance_id = MODEL_TRAINING_SERVER_INSTANCE_ID
        run.save(
            update_fields=[
                "status",
                "attempt_id",
                "owner_id",
                "fencing_token",
                "heartbeat_at",
                "lease_expires_at",
                "started_at",
                "finished_at",
                "next_retry_at",
                "dispatch_error",
                "server_instance_id",
                "updated_at",
            ]
        )
        return ModelTrainingFence(
            run_id=run_uuid,
            attempt_id=attempt_id,
            owner_id=owner_id,
            fencing_token=int(run.fencing_token),
            command_kwargs=validate_ai_model_training_command_kwargs(
                run.command_kwargs
            ),
        )


def _owns_training_run(
    run: AIModelTrainingRun, fence: ModelTrainingFence, now: datetime
) -> bool:
    return run.status == AIModelTrainingRun.STATUS_RUNNING and owns_live_lease(
        current_owner=run.owner_id,
        expected_owner=fence.owner_id,
        current_token=run.fencing_token,
        expected_token=fence.fencing_token,
        current_attempt=run.attempt_id,
        expected_attempt=fence.attempt_id,
        expires_at=run.lease_expires_at,
        now=now,
    )


def _renew_model_training_fence(
    fence: ModelTrainingFence,
    *,
    lease_seconds: int = MODEL_TRAINING_LEASE_SECONDS,
) -> None:
    if lease_seconds < 1:
        raise ValueError("lease_seconds must be positive")
    with transaction.atomic():
        run = AIModelTrainingRun.objects.select_for_update().get(run_id=fence.run_id)
        now = _model_training_database_now(fence.run_id)
        if not _owns_training_run(run, fence, now):
            raise RuntimeError("model-training ownership fence is no longer current")
        run.heartbeat_at = now
        run.lease_expires_at = now + timedelta(seconds=lease_seconds)
        run.save(update_fields=["heartbeat_at", "lease_expires_at", "updated_at"])


def _finish_model_training_run(
    fence: ModelTrainingFence,
    *,
    status: str,
    **updates: Any,
) -> None:
    _validate_model_training_status_transition(
        current_status=AIModelTrainingRun.STATUS_RUNNING,
        target_status=status,
    )
    normalized = _validated_model_training_run_updates(
        {
            "status": status,
            "attempt_id": None,
            "owner_id": "",
            "heartbeat_at": None,
            "lease_expires_at": None,
            **updates,
        }
    )
    with transaction.atomic():
        run = AIModelTrainingRun.objects.select_for_update().get(run_id=fence.run_id)
        owned = _owns_training_run(
            run, fence, _model_training_database_now(fence.run_id)
        )
        updated = owned and AIModelTrainingRun.objects.filter(
            run_id=fence.run_id,
            attempt_id=fence.attempt_id,
            owner_id=fence.owner_id,
            fencing_token=fence.fencing_token,
            status=AIModelTrainingRun.STATUS_RUNNING,
            lease_expires_at__gt=Now(),
        ).update(**normalized)
    if updated != 1:
        if status == AIModelTrainingRun.STATUS_COMPLETED:
            training_metrics.record("stale")
        raise RuntimeError("model-training completion rejected by ownership fence")


class ModelTrainingFenceHeartbeat(LeaseHeartbeat):
    def __init__(self, fence: ModelTrainingFence) -> None:
        super().__init__(
            renew=lambda: _renew_model_training_fence(fence),
            name=f"model-training-heartbeat-{fence.run_id}",
            interval_seconds=heartbeat_interval(MODEL_TRAINING_LEASE_SECONDS),
            lost_error=RuntimeError,
            failure_message="model-training heartbeat failed",
            require_committed_claim=False,
        )


class _TrainingResult(TypedDict, total=False):
    status: str
    artifacts: list[object]


def _coerce_uuid(value: str) -> UUID | None:
    try:
        parsed = UUID(str(value))
        if parsed.version != 4:
            return None
        return parsed
    except (TypeError, ValueError):
        return None


def _parse_model_training_result(output: str) -> dict[str, Any] | None:
    for line in reversed(output.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return cast(dict[str, Any], parsed)
    return None


def _model_training_artifact_paths(result: dict[str, Any] | None) -> dict[str, str]:
    if not result:
        return {}
    paths: dict[str, str] = {}
    for key in (
        "model_path",
        "manifest_path",
        "meta_path",
        "training_result_path",
        "checkpoint_path",
        "onnx_path",
    ):
        value = result.get(key)
        if isinstance(value, str) and value:
            paths[key] = value
    training_result = result.get("training_result")
    if isinstance(training_result, dict):
        training_result_typed = cast(_TrainingResult, training_result)
        artifacts = training_result_typed.get("artifacts")
        if artifacts is not None:
            for artifact in artifacts:
                if not isinstance(artifact, Mapping):
                    continue
                artifact_map = cast(Mapping[str, object], artifact)
                raw_kind = artifact_map.get("kind")
                kind = str(raw_kind or "").strip().lower()
                path = artifact_map.get("path")
                if kind and isinstance(path, str) and path:
                    paths[f"{kind}_path"] = path
    return paths


class _ArtifactLoss(RuntimeError):
    """Missing or corrupt bytes, distinct from an unavailable verifier."""


def _require_model_training_artifacts(
    artifact_paths: Mapping[str, str], result: dict[str, Any] | None
) -> None:
    if not artifact_paths.get("model_path"):
        raise _ArtifactLoss("Model training completed without an artifact manifest.")
    missing = sorted(
        path
        for path in artifact_paths.values()
        if not Path(path).is_file() or not Path(path).stat().st_size
    )
    if missing:
        raise _ArtifactLoss(
            "Model training artifact verification failed before publication: "
            f"missing_count={len(missing)}"
        )

    summary = cast(_TrainingResult | None, (result or {}).get("training_result"))
    if summary is None:
        return  # Legacy commands only returned paths.
    from lx_ai_core.training import TrainingArtifact, TrainingStatus

    if summary.get("status") != TrainingStatus.SUCCESS:
        raise RuntimeError("Training did not report success")
    verified: set[Path] = set()
    for entry in summary.get("artifacts", []):
        artifact = TrainingArtifact.model_validate(entry)
        if (
            artifact.path.stat().st_size != artifact.bytes
            or get_file_hash(artifact.path) != artifact.checksum_sha256
        ):
            raise _ArtifactLoss("Training artifact integrity check failed")
        verified.add(artifact.path)
    if (
        Path(artifact_paths["model_path"]) not in verified
        or not result
        or result.get("model_path") != artifact_paths["model_path"]
    ):
        raise RuntimeError("Training manifest does not cover the model")


def _model_training_staging_root() -> Path:
    return Path(
        getattr(
            settings,
            "MODEL_TRAINING_STAGING_ROOT",
            DEFAULT_MODEL_TRAINING_STAGING_ROOT,
        )
    )


def _create_run_staging_dir(run_id: str) -> Path:
    root = ensure_directory(_model_training_staging_root(), dir_mode=0o750)
    staging_dir = root / f"run-{run_id}-{uuid4().hex}"
    return ensure_directory(staging_dir, dir_mode=0o750)


def _frame_interval_query(intervals: list[tuple[int, int]]) -> Any:
    from django.db.models import Q

    frame_query = Q()
    for start_frame, end_frame in intervals:
        frame_query |= Q(frame_number__gte=start_frame, frame_number__lt=end_frame)
    return frame_query


def _add_segment_training_frames(
    *,
    frames_by_video: dict[int, dict[int, Frame]],
    segments: list[LabelVideoSegment],
) -> None:
    segments_by_video: dict[int, list[LabelVideoSegment]] = defaultdict(list)
    for segment in segments:
        if segment.start_frame_number >= segment.end_frame_number:
            continue
        segment_video = segment.video_file
        segments_by_video[int(segment_video.pk)].append(segment)

    for video_id, video_segments in segments_by_video.items():
        intervals = _merge_frame_intervals(
            [
                (int(segment.start_frame_number), int(segment.end_frame_number))
                for segment in video_segments
            ]
        )
        if not intervals:
            continue

        frames_qs = Frame.objects.select_related("video").filter(video_id=video_id)
        if len(intervals) <= 120:
            frames_qs = frames_qs.filter(_frame_interval_query(intervals))
        else:
            frames_qs = frames_qs.filter(
                frame_number__gte=intervals[0][0],
                frame_number__lt=max(
                    end_frame for _start_frame, end_frame in intervals
                ),
            )

        frame_by_number = frames_by_video.setdefault(int(video_id), {})
        for frame in frames_qs.order_by("frame_number", "pk"):
            frame_number = int(frame.frame_number)
            if any(
                start_frame <= frame_number < end_frame
                for start_frame, end_frame in intervals
            ):
                frame_by_number[frame_number] = frame


def _validate_multilabel_streaming_frames(
    dataset_id: int,
    *,
    annotation_source_scope: str | None = ANNOTATION_SOURCE_SCOPE_ALL,
) -> dict[str, Any]:
    dataset = AIDataSet.objects.get(id=dataset_id)
    source_scope: AnnotationSourceScope = normalize_annotation_source_scope(
        annotation_source_scope
    )
    if dataset.dataset_type != AIDataSet.DATASET_TYPE_IMAGE:
        raise ValueError("Training frame streaming requires an image AIDataSet.")
    if dataset.ai_model_type != AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL:
        raise ValueError(
            "Training frame streaming requires an image_multilabel_classification AIDataSet."
        )

    frames_by_video: dict[int, dict[int, Frame]] = defaultdict(dict)

    annotations, segments = training_annotation_querysets(
        dataset, source_scope=source_scope
    )
    for annotation in annotations:
        frame = annotation.frame
        frames_by_video[int(frame.video.pk)][frame.frame_number] = frame
    _add_segment_training_frames(
        frames_by_video=frames_by_video,
        segments=list(segments),
    )

    for frame_by_number in frames_by_video.values():
        if frame_by_number:
            validate_processed_training_frame(next(iter(frame_by_number.values())))

    return {
        "dataset_id": dataset_id,
        "annotation_source_scope": source_scope,
        "frame_source": "processed_video_stream",
        "frame_count": sum(len(frames) for frames in frames_by_video.values()),
        "video_count": len(frames_by_video),
    }


def prepare_model_training_inputs(
    command_kwargs: dict[str, Any],
) -> dict[str, Any]:
    command_name = str(
        command_kwargs.get("_command_name") or "train_image_multilabel_model"
    )
    if command_name != "train_image_multilabel_model":
        return {"prepared": False, "reason": "not_image_multilabel"}

    dataset_id = command_kwargs.get("dataset_id")
    if dataset_id is None:
        return {"prepared": False, "reason": "missing_dataset_id"}
    annotation_source_scope: AnnotationSourceScope = normalize_annotation_source_scope(
        command_kwargs.get("annotation_source_scope")
    )
    return {
        "prepared": True,
        **_validate_multilabel_streaming_frames(
            int(dataset_id),
            annotation_source_scope=annotation_source_scope,
        ),
    }


def _mark_lost_model_training_runs() -> None:
    # Legacy publications can lose their entire manifest. Require explicit expiry.
    candidates = AIModelTrainingRun.objects.filter(
        Q(
            status=AIModelTrainingRun.STATUS_LOST,
            error=_LEASE_EXPIRED,
            result__isnull=True,
            artifact_paths={},
            retry_count__lt=F("max_retries"),
        )
        | Q(
            status__in=[
                AIModelTrainingRun.STATUS_QUEUED,
                AIModelTrainingRun.STATUS_RUNNING,
            ],
            updated_at__lt=Now() - MODEL_TRAINING_DISPATCH_TIMEOUT,
        )
        | Q(status=AIModelTrainingRun.STATUS_RUNNING, lease_expires_at__lte=Now())
    )
    for run_uuid in candidates.values_list("run_id", flat=True):
        with transaction.atomic():
            run = candidates.select_for_update().filter(run_id=run_uuid).first()
            if run is None:
                continue
            database_now = _model_training_database_now(run_uuid)
            if run.status == AIModelTrainingRun.STATUS_RUNNING:
                if lease_phase(run.lease_expires_at, database_now) == LeaseVerdict.LIVE:
                    continue
                _validate_model_training_status_transition(
                    current_status=run.status,
                    target_status=AIModelTrainingRun.STATUS_LOST,
                )
                run.status = AIModelTrainingRun.STATUS_LOST
                run.attempt_id = None
                run.owner_id = ""
                run.heartbeat_at = None
                run.lease_expires_at = None
                run.finished_at = database_now
                run.error = _LEASE_EXPIRED
                run.save(
                    update_fields=[
                        "status",
                        "attempt_id",
                        "owner_id",
                        "heartbeat_at",
                        "lease_expires_at",
                        "finished_at",
                        "error",
                        "updated_at",
                    ]
                )
                continue
            if run.status == AIModelTrainingRun.STATUS_LOST:
                _validate_model_training_status_transition(
                    current_status=run.status,
                    target_status=AIModelTrainingRun.STATUS_RETRY_WAIT,
                )
                run.status = AIModelTrainingRun.STATUS_RETRY_WAIT
                run.retry_count += 1
                run.next_retry_at = database_now
                run.save(
                    update_fields=[
                        "status",
                        "retry_count",
                        "next_retry_at",
                        "updated_at",
                    ]
                )
                transaction.on_commit(
                    lambda: training_metrics.record("retry"), robust=True
                )
                continue
            if (
                run.status == AIModelTrainingRun.STATUS_QUEUED
                and run.updated_at < database_now - MODEL_TRAINING_DISPATCH_TIMEOUT
            ):
                _schedule_model_training_dispatch_retry(
                    run_uuid,
                    error="Training dispatch was not acknowledged before timeout.",
                )


def _model_training_run_payload(run: AIModelTrainingRun) -> dict[str, Any]:
    request_payload = cast(dict[str, object], run.request_payload or {})
    command_kwargs = cast(dict[str, object], run.command_kwargs or {})
    training_target = cast(
        str | None,
        request_payload.get("training_target"),
    )
    if training_target not in {
        MODEL_TRAINING_TARGET_IMAGE_MULTILABEL,
        MODEL_TRAINING_TARGET_PHI_REGION_DETECTOR,
    }:
        training_target = (
            MODEL_TRAINING_TARGET_PHI_REGION_DETECTOR
            if run.ai_model_type == MODEL_TRAINING_TARGET_PHI_REGION_DETECTOR
            else MODEL_TRAINING_TARGET_IMAGE_MULTILABEL
        )

    annotation_source_scope = None
    if training_target == MODEL_TRAINING_TARGET_IMAGE_MULTILABEL:
        annotation_source_scope_raw = request_payload.get("annotation_source_scope")
        if not isinstance(annotation_source_scope_raw, str):
            annotation_source_scope_raw = command_kwargs.get("annotation_source_scope")
            if not isinstance(annotation_source_scope_raw, str):
                annotation_source_scope_raw = None
        annotation_source_scope = normalize_annotation_source_scope(
            annotation_source_scope_raw
        )

    dataset = run.dataset
    dataset_id = dataset.pk if dataset is not None else None

    return {
        "run_id": run.run_key,
        "training_target": training_target,
        "annotation_source_scope": annotation_source_scope,
        "status": run.status,
        "dataset_id": dataset_id,
        "dataset_name": run.dataset_name,
        "dataset_type": run.dataset_type,
        "ai_model_type": run.ai_model_type,
        "backbone_name": run.backbone_name,
        "feature_mode": run.feature_mode,
        "freeze_backbone": run.freeze_backbone,
        "epochs": run.epochs,
        "batch_size": run.batch_size,
        "labelset_version": run.labelset_version,
        "treat_unlabeled_as_negative": run.treat_unlabeled_as_negative,
        "backbone_checkpoint": run.backbone_checkpoint,
        "created_at": _isoformat(run.created_at),
        "started_at": _isoformat(run.started_at),
        "finished_at": _isoformat(run.finished_at),
        "result": run.result,
        "artifact_paths": run.artifact_paths,
        "error": run.error or None,
        "stdout": run.stdout,
        "stderr": run.stderr,
    }


def _isoformat(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat().replace("+00:00", "Z")


def _execute_model_training_run(
    run_id: str,
    *,
    command_kwargs: dict[str, Any] | None = None,
    raise_on_error: bool = False,
) -> None:
    run_uuid = _coerce_uuid(run_id)
    if run_uuid is None:
        return

    fence = _claim_model_training_run(run_uuid)
    if fence is None:
        return
    # Old producers may send options. Only the claimed database snapshot is authoritative.
    command_kwargs = fence.command_kwargs
    staging_dir: Path | None = None
    stdout = StringIO()
    stderr = StringIO()
    heartbeat = ModelTrainingFenceHeartbeat(fence)
    try:
        with heartbeat:
            staging_dir = _create_run_staging_dir(run_id)
            preparation = prepare_model_training_inputs(
                command_kwargs,
            )
            stdout.write(
                f"[TRAINING_JOB] input_preparation={json.dumps(preparation)}\n"
            )
            command_name = str(
                command_kwargs.get("_command_name") or "train_image_multilabel_model"
            )
            command_options = {
                key: value
                for key, value in command_kwargs.items()
                if not key.startswith("_")
            }
            if command_name == "train_phi_region_detector":
                command_options["output_dir"] = str(
                    Path(command_options["output_dir"]) / fence.attempt_id.hex
                )
            elif command_name != "train_image_multilabel_model":
                raise ValueError("Unsupported model training command")
            call_command(
                command_name,
                stdout=stdout,
                stderr=stderr,
                **command_options,
            )
            output = stdout.getvalue()
            error_output = stderr.getvalue()
            result = _parse_model_training_result(output)
            try:
                validated_result = validate_ai_model_training_result_payload(result)
                artifact_paths = validate_ai_model_training_artifact_paths(
                    _model_training_artifact_paths(validated_result)
                )
                _require_model_training_artifacts(artifact_paths, validated_result)
            except (ValueError, RuntimeError, OSError):
                training_metrics.record("failure")
                raise
        heartbeat.check()
        _finish_model_training_run(
            fence,
            status=AIModelTrainingRun.STATUS_COMPLETED,
            finished_at=timezone.now(),
            stdout=output,
            stderr=error_output,
            result=validated_result,
            artifact_paths=artifact_paths,
            error="",
        )
    except Exception as exc:
        heartbeat.check()
        output = stdout.getvalue()
        error_output = stderr.getvalue()
        trace = traceback.format_exc()
        combined_output = "\n".join(
            chunk for chunk in (output, error_output, trace) if chunk
        ).strip()
        try:
            _finish_model_training_run(
                fence,
                status=AIModelTrainingRun.STATUS_FAILED,
                finished_at=timezone.now(),
                stdout=combined_output,
                stderr=error_output,
                error=str(exc),
                result=None,
                artifact_paths={},
            )
        except RuntimeError:
            if raise_on_error:
                raise
        if raise_on_error:
            raise
    finally:
        if staging_dir is not None:
            safe_rmtree(staging_dir, missing_ok=True)


def _launch_model_training_run(
    run_id: str,
    *,
    command_kwargs: dict[str, Any],
) -> None:
    transaction.on_commit(lambda: _dispatch_model_training_run(run_id))


def _dispatch_model_training_run(run_id: str) -> None:
    mode = str(getattr(settings, "MODEL_TRAINING_JOB_MODE", "celery")).lower()
    if mode == "celery":
        from endoreg_db.tasks import run_model_training_task

        try:
            ensure_secure_transport_for_job_kind(HeavyJobKind.MODEL_TRAINING)
            run_model_training_task.apply_async(
                args=(run_id,),
                queue=getattr(settings, "CELERY_TRAINING_QUEUE", "model_training"),
                routing_key=getattr(
                    settings, "CELERY_TRAINING_QUEUE", "model_training"
                ),
            )
        except Exception as exc:
            run_uuid = _coerce_uuid(run_id)
            if run_uuid is not None:
                _schedule_model_training_dispatch_retry(run_uuid, error=str(exc))
            raise
        return
    if mode == "inline":
        _execute_model_training_run(run_id)
        return
    if mode != "thread":
        mode = "thread"

    thread = threading.Thread(
        target=_execute_model_training_run,
        kwargs={"run_id": run_id},
        daemon=True,
    )
    thread.start()


def _schedule_model_training_dispatch_retry(run_uuid: UUID, *, error: str) -> None:
    with transaction.atomic():
        run = AIModelTrainingRun.objects.select_for_update().get(run_id=run_uuid)
        if run.status != AIModelTrainingRun.STATUS_QUEUED:
            return
        now = _model_training_database_now(run_uuid)
        retry = decide_model_training_dispatch_retry(
            run.status, run.retry_count, run.max_retries
        )
        if retry is None:
            run.status = AIModelTrainingRun.STATUS_FAILED
            run.finished_at = now
            run.next_retry_at = None
        else:
            run.retry_count, delay_seconds = retry
            run.status = AIModelTrainingRun.STATUS_RETRY_WAIT
            run.next_retry_at = now + timedelta(seconds=delay_seconds)
        run.dispatch_error = error
        run.save(
            update_fields=[
                "status",
                "retry_count",
                "next_retry_at",
                "dispatch_error",
                "finished_at",
                "updated_at",
            ]
        )
        if retry is not None:
            transaction.on_commit(lambda: training_metrics.record("retry"), robust=True)


def dispatch_due_model_training_retries(*, limit: int = 25) -> int:
    if limit < 1:
        raise ValueError("limit must be positive")
    dispatched = 0
    due = AIModelTrainingRun.objects.filter(
        status=AIModelTrainingRun.STATUS_RETRY_WAIT, next_retry_at__lte=Now()
    ).order_by("next_retry_at", "pk")
    for run_uuid in due.values_list("run_id", flat=True)[:limit]:
        with transaction.atomic():
            run = due.select_for_update().filter(run_id=run_uuid).first()
            if run is None:
                continue
            _validate_model_training_status_transition(
                current_status=run.status,
                target_status=AIModelTrainingRun.STATUS_QUEUED,
            )
            run.status = AIModelTrainingRun.STATUS_QUEUED
            run.next_retry_at = None
            run.save(update_fields=["status", "next_retry_at", "updated_at"])
            command_kwargs = cast(dict[str, Any], run.command_kwargs)
        try:
            _launch_model_training_run(run.run_key, command_kwargs=command_kwargs)
        except Exception as exc:
            # A broker failure inside the dispatcher has already recorded the
            # outcome (next retry or FAILED). A failure before that point would
            # leave the run QUEUED with no retry, so record it here; this is a
            # no-op once the run has left QUEUED.
            _schedule_model_training_dispatch_retry(run_uuid, error=str(exc))
            logger.warning(
                "Model training retry dispatch failed",
                extra={"run_id": str(run_uuid)},
                exc_info=True,
            )
            continue
        dispatched += 1
    return dispatched


def reconcile_model_training_artifacts(*, limit: int = 100) -> int:
    if limit < 1:
        raise ValueError("limit must be positive")
    lost = 0
    # The periodic worker has a bounded I/O budget. Cache eviction restarts
    # the sweep without changing publication timestamps or recording approval.
    cursor_key = "endoreg_db:training:artifact_cursor"
    after = cache.get(cursor_key, 0)
    runs = list(
        AIModelTrainingRun.objects.filter(
            status=AIModelTrainingRun.STATUS_COMPLETED, pk__gt=after
        )
        .order_by("pk")
        .only("status", "fencing_token", "artifact_paths", "result")[: limit + 1]
    )
    for run in runs[:limit]:
        try:
            artifact_paths = validate_ai_model_training_artifact_paths(
                run.artifact_paths
            )
            result = validate_ai_model_training_result_payload(run.result)
            _require_model_training_artifacts(artifact_paths, result)
        except _ArtifactLoss:
            pass
        except (OSError, RuntimeError, ValueError):
            # A broken verifier must neither declare loss nor starve later runs.
            cache.set(cursor_key, run.pk, timeout=None)
            raise
        else:
            continue
        _validate_model_training_status_transition(
            current_status=run.status,
            target_status=AIModelTrainingRun.STATUS_LOST,
        )
        updated = AIModelTrainingRun.objects.filter(
            pk=run.pk,
            fencing_token=run.fencing_token,
            status=AIModelTrainingRun.STATUS_COMPLETED,
        ).update(
            status=AIModelTrainingRun.STATUS_LOST,
            error="Confirmed model-training artifact loss after successful publication.",
            finished_at=Now(),
            updated_at=Now(),
        )
        if updated == 1:
            transaction.on_commit(
                lambda: training_metrics.record("failure"), robust=True
            )
            lost += 1
    cache.set(cursor_key, runs[limit - 1].pk if len(runs) > limit else 0, timeout=None)
    return lost
