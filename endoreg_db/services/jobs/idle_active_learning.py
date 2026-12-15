# pyright: reportPrivateUsage=false
"""Idle-time active-learning retraining: gate, plan broad-segment frames, queue training.

This module only gathers raw observations and persists results. Every
decision (queue counting, quiet window, GPU thresholds, new-label and cooldown
arithmetic, per-tick run budget) is made by the native reducers in
``rust/endoreg_rust_backend/src/runtime/idle_gate.rs``. Unknown queue or GPU
state blocks the run. A queued run is never promoted: ``AiModel.active_meta`` stays a human
decision.

The segment plan is protected evidence written beside the run. The image
multilabel trainer still streams every eligible segment frame; consuming the
plan's frame subset and weights is a separate trainer change.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol, cast
from importlib import import_module

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models.aidataset.aidataset import AIDataSet, AIModelTrainingRun
from endoreg_db.models.label.label_video_segment.label_video_segment import (
    LabelVideoSegment,
)
from endoreg_db.models.media.frame.frame import Frame
from endoreg_db.services.datasets.training_manifests import approved_video_filter
from endoreg_db.services.datasets.training_selection import (
    training_annotation_querysets,
)
from endoreg_db.services.jobs.heavy_jobs import WorkloadQueue, queue_name
from endoreg_db.utils.file_operations import atomic_create_file
from endoreg_db.utils.paths import ensure_within_runtime_root, get_runtime_paths

logger = logging.getLogger(__name__)

SETTINGS_NAME = "ENDOREG_IDLE_ACTIVE_LEARNING"
IDLE_TRIGGER = "idle_active_learning"
LAST_BUSY_CACHE_KEY = "endoreg_db:idle_active_learning:last_busy_epoch"
_WATCHED_QUEUES: tuple[WorkloadQueue, ...] = (
    WorkloadQueue.PIPELINE,
    WorkloadQueue.FFMPEG_MEDIA,
    WorkloadQueue.INFERENCE,
    WorkloadQueue.MODEL_TRAINING,
    WorkloadQueue.LLM_INFERENCE,
)


class IdleRetrainingDecision(StrEnum):
    """Python mirror of the native decision tokens."""

    RUN = "run"
    TICK_BUDGET_EXHAUSTED = "tick_budget_exhausted"
    TRAINING_IN_PROGRESS = "training_in_progress"
    QUEUE_STATE_UNKNOWN = "queue_state_unknown"
    QUEUES_BUSY = "queues_busy"
    NOT_QUIET_LONG_ENOUGH = "not_quiet_long_enough"
    GPU_STATE_UNKNOWN = "gpu_state_unknown"
    GPU_BUSY = "gpu_busy"
    GPU_MEMORY_LOW = "gpu_memory_low"
    INSUFFICIENT_NEW_LABELS = "insufficient_new_labels"
    COOLDOWN = "cooldown"


class IdleSegmentPlanConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    budget: int = Field(default=4096, ge=1)
    boundary_margin_frames: int = Field(default=25, ge=0)
    boundary_floor: float = Field(default=0.3, ge=0.0, le=1.0)
    mass_exponent: float = Field(default=0.5, ge=0.0, le=1.0)
    min_frames_per_segment: int = Field(default=2, ge=0)


class IdleTrainingTemplate(BaseModel):
    """Image multilabel run options; values mirror the training API choices."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    backbone_name: Literal[
        "gastro_rn50",
        "resnet50_imagenet",
        "resnet50_random",
        "efficientnet_b0_imagenet",
    ]
    feature_mode: Literal["freeze_backbone", "fine_tune_backbone"] = "freeze_backbone"
    labelset_version: int = Field(ge=1)
    epochs: int = Field(default=10, ge=1)
    batch_size: int = Field(default=32, ge=1)
    device: Literal["auto", "cpu", "cuda"] = "auto"
    treat_unlabeled_as_negative: Literal[False] = False
    annotation_source_scope: Literal["all", "frame_only", "segment_only"] = "all"


def _no_dataset_ids() -> list[int]:
    return []


class IdleActiveLearningSettings(BaseModel):
    """Validated ``ENDOREG_IDLE_ACTIVE_LEARNING`` settings; disabled unless configured."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    enabled: bool = False
    dataset_ids: list[int] = Field(default_factory=_no_dataset_ids)
    training: IdleTrainingTemplate | None = None
    plan: IdleSegmentPlanConfig = Field(default_factory=IdleSegmentPlanConfig)
    min_quiet_seconds: int = Field(default=900, ge=0)
    max_gpu_utilization_percent: float = Field(default=15.0, ge=0.0, le=100.0)
    min_gpu_free_memory_fraction: float = Field(default=0.6, ge=0.0, le=1.0)
    min_new_reviewed_segments: int = Field(default=10, ge=1)
    cooldown_seconds: int = Field(default=24 * 3600, ge=0)
    max_runs_per_tick: int = Field(default=1, ge=1)
    require_gpu: bool = True

    def require_training(self) -> IdleTrainingTemplate:
        if self.training is None:
            raise ValueError(f"{SETTINGS_NAME}.training is required when enabled.")
        return self.training


def load_idle_active_learning_settings() -> IdleActiveLearningSettings:
    raw: object = getattr(settings, SETTINGS_NAME, None)
    try:
        resolved = IdleActiveLearningSettings.model_validate(raw or {})
    except ValidationError as exc:
        raise ValueError(f"{SETTINGS_NAME} is invalid: {exc}") from exc
    if resolved.enabled:
        resolved.require_training()
        if not resolved.dataset_ids:
            raise ValueError(
                f"{SETTINGS_NAME}.dataset_ids must not be empty when enabled."
            )
    return resolved


@dataclass(frozen=True, slots=True)
class SystemSignals:
    busy_queue_jobs: int | None
    quiet_seconds: int
    gpu_utilization_percent: float | None
    gpu_free_memory_fraction: float | None


@dataclass(frozen=True, slots=True)
class DatasetObservation:
    open_training_runs: int
    reviewed_segment_count: int
    previous_reviewed_segment_count: int | None
    last_run_epoch: float | None


@dataclass(frozen=True, slots=True)
class IdleTickOutcome:
    dataset_id: int
    decision: IdleRetrainingDecision
    run_id: str | None = None
    plan_path: str | None = None


def _routing_keys(
    replies: Mapping[str, Iterable[Mapping[str, Any]]],
) -> list[str | None]:
    keys: list[str | None] = []
    for tasks in replies.values():
        for task in tasks:
            delivery: Mapping[str, Any] = task.get("delivery_info") or {}
            key = delivery.get("routing_key")
            keys.append(key if isinstance(key, str) else None)
    return keys


def collect_busy_queue_jobs(*, timeout_seconds: float = 2.0) -> int | None:
    """Active plus reserved tasks on heavy queues; ``None`` when unobservable."""
    from celery import current_app

    inspector = current_app.control.inspect(timeout=timeout_seconds)
    active = inspector.active()
    reserved = inspector.reserved()
    if active is None or reserved is None:
        return None
    return native.count_watched_queue_tasks(
        _routing_keys(active) + _routing_keys(reserved),
        [queue_name(queue) for queue in _WATCHED_QUEUES],
    )


def collect_gpu_state() -> tuple[float | None, float | None]:
    """Return (utilization percent, free memory fraction); ``None`` when unknown."""
    try:
        import torch
    except ImportError:
        return None, None
    if not torch.cuda.is_available():
        return None, None
    free, total = torch.cuda.mem_get_info()
    free_fraction = float(free) / float(total) if total else None
    try:
        utilization: float | None = float(torch.cuda.utilization())
    except (ModuleNotFoundError, RuntimeError):
        # torch needs pynvml for utilization; treat as unobservable.
        utilization = None
    return utilization, free_fraction


def collect_system_signals(
    config: IdleActiveLearningSettings, *, now_epoch: float | None = None
) -> SystemSignals:
    busy = collect_busy_queue_jobs()
    utilization, free_fraction = collect_gpu_state()
    current = time.time() if now_epoch is None else now_epoch
    last_busy = cache.get(LAST_BUSY_CACHE_KEY)
    quiet_seconds, busy_now = native.observe_idle_quiet(
        busy_queue_jobs=busy,
        gpu_utilization_percent=utilization,
        last_busy_epoch=float(last_busy)
        if isinstance(last_busy, (int, float))
        else None,
        now_epoch=current,
        max_gpu_utilization_percent=config.max_gpu_utilization_percent,
    )
    if busy_now:
        cache.set(LAST_BUSY_CACHE_KEY, current, timeout=None)
    return SystemSignals(
        busy_queue_jobs=busy,
        quiet_seconds=quiet_seconds,
        gpu_utilization_percent=utilization,
        gpu_free_memory_fraction=free_fraction,
    )


def _reviewed_segments(
    dataset: AIDataSet, template: IdleTrainingTemplate
) -> list[LabelVideoSegment]:
    _annotations, segments = training_annotation_querysets(
        dataset, source_scope=template.annotation_source_scope
    )
    # The model constraint already guarantees start_frame_number < end_frame_number.
    return list(segments.filter(approved_video_filter("video_file__")))


def observe_dataset(
    dataset: AIDataSet, *, reviewed_segment_count: int
) -> DatasetObservation:
    runs = AIModelTrainingRun.objects.filter(dataset=dataset)
    last_idle_run = (
        runs.filter(request_payload__idle_active_learning__trigger=IDLE_TRIGGER)
        .order_by("-created_at")
        .first()
    )
    previous_count: int | None = None
    last_run_epoch: float | None = None
    if last_idle_run is not None:
        provenance = cast(dict[str, Any], last_idle_run.request_payload)[
            "idle_active_learning"
        ]
        previous_count = int(provenance["reviewed_segment_count"])
        last_run_epoch = last_idle_run.created_at.timestamp()
    return DatasetObservation(
        open_training_runs=runs.exclude(
            status__in=AIModelTrainingRun.TERMINAL_STATUSES
        ).count(),
        reviewed_segment_count=reviewed_segment_count,
        previous_reviewed_segment_count=previous_count,
        last_run_epoch=last_run_epoch,
    )


def decide(
    system: SystemSignals,
    dataset: DatasetObservation,
    config: IdleActiveLearningSettings,
    *,
    runs_queued_this_tick: int,
    now_epoch: float | None = None,
) -> IdleRetrainingDecision:
    token = native.decide_idle_retraining(
        runs_queued_this_tick=runs_queued_this_tick,
        open_training_runs=dataset.open_training_runs,
        busy_queue_jobs=system.busy_queue_jobs,
        quiet_seconds=system.quiet_seconds,
        gpu_utilization_percent=system.gpu_utilization_percent,
        gpu_free_memory_fraction=system.gpu_free_memory_fraction,
        reviewed_segment_count=dataset.reviewed_segment_count,
        previous_reviewed_segment_count=dataset.previous_reviewed_segment_count,
        last_run_epoch=dataset.last_run_epoch,
        now_epoch=time.time() if now_epoch is None else now_epoch,
        min_quiet_seconds=config.min_quiet_seconds,
        max_gpu_utilization_percent=config.max_gpu_utilization_percent,
        min_gpu_free_memory_fraction=config.min_gpu_free_memory_fraction,
        min_new_reviewed_segments=config.min_new_reviewed_segments,
        cooldown_seconds=config.cooldown_seconds,
        max_runs_per_tick=config.max_runs_per_tick,
        require_gpu=config.require_gpu,
    )
    # Unknown tokens raise ValueError: the mirror must stay exhaustive.
    return IdleRetrainingDecision(token)


def _segment_label_name(segment: LabelVideoSegment) -> str:
    label = segment.label
    if label is None:
        raise ValueError(f"Reviewed segment {segment.pk} has no label.")
    return str(label.name)


class _SegmentTrainingModule(Protocol):
    AnnotationSegment: type[BaseModel]
    SegmentFrame: type[BaseModel]
    SegmentTrainingConfig: type[BaseModel]

    def plan_segment_training_frames(
        self, segments: list[BaseModel], frames: list[BaseModel], *, config: BaseModel
    ) -> BaseModel: ...


def build_segment_training_plan(
    segments: list[LabelVideoSegment], config: IdleSegmentPlanConfig
) -> dict[str, Any]:
    """Plan a weighted frame subset from reviewed broad segments via lx-ai-core."""
    try:
        training = cast(
            _SegmentTrainingModule, import_module("lx_ai_core.segment_training")
        )
    except ModuleNotFoundError as exc:
        if exc.name not in {"lx_ai_core", "lx_ai_core.segment_training"}:
            raise
        raise RuntimeError(
            "lx-ai-core with segment_training is required for idle active learning."
        ) from exc

    label_names = sorted({_segment_label_name(segment) for segment in segments})
    label_index = {name: index for index, name in enumerate(label_names)}
    plan_segments: list[BaseModel] = []
    plan_frames: list[BaseModel] = []
    for segment in segments:
        position = label_index[_segment_label_name(segment)]
        video_id = int(segment.video_file.pk)
        labels = [0.0] * len(label_names)
        labels[position] = 1.0
        # A segment asserts only its own label; other labels stay unknown.
        mask = [0] * len(label_names)
        mask[position] = 1
        plan_segments.append(
            training.AnnotationSegment(
                segment_id=segment.pk,
                video_id=video_id,
                start_frame=segment.start_frame_number,
                end_frame=segment.end_frame_number,
                labels=labels,
                label_mask=mask,
            )
        )
        rows = Frame.objects.filter(
            video_id=video_id,
            frame_number__gte=segment.start_frame_number,
            frame_number__lt=segment.end_frame_number,
        ).values_list("pk", "frame_number")
        for frame_id, frame_number in rows.order_by("frame_number", "pk"):
            plan_frames.append(
                training.SegmentFrame(
                    sample_index=len(plan_frames),
                    segment_id=segment.pk,
                    video_id=video_id,
                    frame_number=frame_number,
                    frame_id=frame_id,
                )
            )
    plan = training.plan_segment_training_frames(
        plan_segments,
        plan_frames,
        config=training.SegmentTrainingConfig(**config.model_dump()),
    )
    return {"label_names": label_names, **plan.model_dump(mode="json")}


def _write_plan(
    dataset_id: int, run_key: str, plan: Mapping[str, Any]
) -> tuple[Path, str]:
    payload = (json.dumps(plan, allow_nan=False, indent=2) + "\n").encode("utf-8")
    destination = ensure_within_runtime_root(
        get_runtime_paths().runtime_root
        / "active_learning"
        / "idle_plans"
        / str(dataset_id)
        / f"{run_key}.json"
    )
    written = atomic_create_file(
        destination=destination,
        content=[payload],
        required_bytes=len(payload),
        file_mode=0o600,
        dir_mode=0o700,
    )
    return written, hashlib.sha256(payload).hexdigest()


def queue_idle_training_run(
    dataset: AIDataSet,
    *,
    template: IdleTrainingTemplate,
    plan: Mapping[str, Any],
    reviewed_segment_count: int,
) -> tuple[AIModelTrainingRun, Path]:
    """Create one queued image multilabel run with its plan; never promotes models."""
    from endoreg_db.services.jobs.model_training_jobs import (
        MODEL_TRAINING_SERVER_INSTANCE_ID,
        MODEL_TRAINING_TARGET_IMAGE_MULTILABEL,
        _launch_model_training_run,
    )

    if (
        dataset.dataset_type != AIDataSet.DATASET_TYPE_IMAGE
        or dataset.ai_model_type != AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL
    ):
        raise ValueError("Idle active learning requires an image multilabel dataset.")
    freeze_backbone = template.feature_mode == "freeze_backbone"
    command_kwargs: dict[str, Any] = {
        "_command_name": "train_image_multilabel_model",
        "dataset_id": dataset.pk,
        "backbone_name": template.backbone_name,
        "backbone_checkpoint": None,
        "epochs": template.epochs,
        "batch_size": template.batch_size,
        "labelset_version": template.labelset_version,
        "device": template.device,
        "freeze_backbone": freeze_backbone,
        "annotation_source_scope": template.annotation_source_scope,
        "treat_unlabeled_as_negative": template.treat_unlabeled_as_negative,
    }
    run_id = uuid.uuid4()
    # Evidence first: a run row never references a plan that was not published.
    plan_path, plan_sha256 = _write_plan(dataset.pk, run_id.hex, plan)
    with transaction.atomic():
        run = AIModelTrainingRun.objects.create(
            run_id=run_id,
            dataset=dataset,
            dataset_name=dataset.name or "",
            dataset_type=dataset.dataset_type,
            ai_model_type=dataset.ai_model_type,
            backbone_name=template.backbone_name,
            feature_mode=template.feature_mode,
            freeze_backbone=freeze_backbone,
            epochs=template.epochs,
            batch_size=template.batch_size,
            labelset_version=template.labelset_version,
            treat_unlabeled_as_negative=template.treat_unlabeled_as_negative,
            request_payload={
                "training_target": MODEL_TRAINING_TARGET_IMAGE_MULTILABEL,
                "dataset_id": dataset.pk,
                **template.model_dump(),
                "idle_active_learning": {
                    "trigger": IDLE_TRIGGER,
                    "plan_path": str(plan_path),
                    "plan_sha256": plan_sha256,
                    "reviewed_segment_count": reviewed_segment_count,
                    "planned_frame_count": len(plan["frames"]),
                    "candidate_frame_count": int(plan["candidate_count"]),
                },
            },
            command_kwargs=command_kwargs,
            status=AIModelTrainingRun.STATUS_QUEUED,
            server_instance_id=MODEL_TRAINING_SERVER_INSTANCE_ID,
        )
        transaction.on_commit(
            lambda: _launch_model_training_run(
                run.run_key, command_kwargs=command_kwargs
            )
        )
    return run, plan_path


def run_idle_active_learning_tick(
    *,
    config: IdleActiveLearningSettings | None = None,
    system: SystemSignals | None = None,
) -> list[IdleTickOutcome]:
    resolved = config or load_idle_active_learning_settings()
    if not resolved.enabled:
        return []
    template = resolved.require_training()
    observed = system or collect_system_signals(resolved)
    outcomes: list[IdleTickOutcome] = []
    runs_queued = 0
    for dataset_id in resolved.dataset_ids:
        dataset = AIDataSet.objects.get(pk=dataset_id)
        segments = _reviewed_segments(dataset, template)
        observation = observe_dataset(dataset, reviewed_segment_count=len(segments))
        decision = decide(
            observed, observation, resolved, runs_queued_this_tick=runs_queued
        )
        logger.info(
            json.dumps(
                {
                    "event": "endoreg_db.idle_active_learning.decision",
                    "dataset_id": dataset_id,
                    "decision": decision.value,
                    "busy_queue_jobs": observed.busy_queue_jobs,
                    "quiet_seconds": observed.quiet_seconds,
                    "reviewed_segment_count": observation.reviewed_segment_count,
                }
            )
        )
        if decision is not IdleRetrainingDecision.RUN:
            outcomes.append(IdleTickOutcome(dataset_id=dataset_id, decision=decision))
            continue
        plan = build_segment_training_plan(segments, resolved.plan)
        run, plan_path = queue_idle_training_run(
            dataset,
            template=template,
            plan=plan,
            reviewed_segment_count=observation.reviewed_segment_count,
        )
        runs_queued += 1
        outcomes.append(
            IdleTickOutcome(
                dataset_id=dataset_id,
                decision=decision,
                run_id=run.run_key,
                plan_path=str(plan_path),
            )
        )
    return outcomes
