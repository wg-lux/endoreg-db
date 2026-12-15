from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.utils.file_operations import (
    atomic_write_file,
    ensure_directory,
    set_path_mode,
)
from endoreg_db.utils.hashs import get_bytes_hash

_SHA256_PATTERN = r"^[0-9a-f]{64}$"


class RuleResources(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    threads: int = Field(ge=1)
    mem_mb: int = Field(ge=1)
    rust_workers: int = Field(default=1, ge=1)
    ffmpeg_threads: int = Field(default=1, ge=1)
    gpu: int = Field(default=0, ge=0)
    runtime_minutes: int = Field(default=360, ge=1)

    @model_validator(mode="after")
    def validate_thread_budgets(self) -> "RuleResources":
        native.validate_workflow_thread_budgets(
            self.threads, self.rust_workers, self.ffmpeg_threads
        )
        return self


class ImportResources(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    video: RuleResources
    report: RuleResources
    video_transcode: RuleResources | None = None
    video_hls: RuleResources | None = None

    @property
    def resolved_video_transcode(self) -> RuleResources:
        return self.video_transcode or self.video

    @property
    def resolved_video_hls(self) -> RuleResources:
        return self.video_hls or self.video


class ImportJob(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    source: Path
    center_name: str = Field(min_length=1)
    retry: bool = False


class VideoImportJob(ImportJob):
    processor_name: str = Field(min_length=1)


class ReportImportJob(ImportJob):
    @field_validator("source")
    @classmethod
    def validate_report_source_suffix(cls, source: Path) -> Path:
        native.validate_workflow_report_suffix(source.suffix)
        return source


class _VideoReference(Protocol):
    @property
    def video_id(self) -> int | None: ...

    @property
    def import_job(self) -> str | None: ...

    @property
    def transcode_job(self) -> str | None: ...


class VideoTranscodeJob(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    video_id: int | None = Field(default=None, ge=1)
    import_job: str | None = None
    transcode_job: None = None
    apply: bool = False
    quality_mode: Literal["fast", "balanced", "quality"] = "balanced"
    force_cpu: bool = False
    allow_larger: bool = False

    @model_validator(mode="after")
    def validate_reference(self) -> "VideoTranscodeJob":
        _validate_exactly_one_video_reference(self)
        return self


class VideoHlsMaterializationJob(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    video_id: int | None = Field(default=None, ge=1)
    import_job: str | None = None
    transcode_job: str | None = None
    artifact_kind: Literal["raw", "processed"] = "processed"
    force: bool = False

    @model_validator(mode="after")
    def validate_reference(self) -> "VideoHlsMaterializationJob":
        _validate_exactly_one_video_reference(self)
        return self


def _validate_exactly_one_video_reference(job: _VideoReference) -> None:
    native.validate_workflow_video_reference(
        job.video_id is not None,
        job.import_job is not None,
        job.transcode_job is not None,
    )


class WorkflowConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    django_settings_module: str | None
    receipt_directory: Path
    log_directory: Path = Path("results/import_logs")
    batch_id: str | None = None
    resources: ImportResources
    video_imports: dict[str, VideoImportJob]
    report_imports: dict[str, ReportImportJob]
    video_transcodes: dict[str, VideoTranscodeJob] = Field(default_factory=dict)
    video_hls_materializations: dict[str, VideoHlsMaterializationJob] = Field(
        default_factory=dict
    )

    @field_validator("django_settings_module")
    @classmethod
    def validate_settings_module(cls, value: str | None) -> str | None:
        if value == "":
            raise ValueError("django_settings_module cannot be empty")
        return value

    @field_validator("batch_id")
    @classmethod
    def validate_batch_id(cls, value: str | None) -> str | None:
        native.validate_workflow_batch_id(value)
        return value

    @model_validator(mode="after")
    def validate_job_identifiers(self) -> "WorkflowConfig":
        native.validate_workflow_job_references(
            list(self.video_imports),
            list(self.report_imports),
            {
                identifier: (job.import_job, job.apply)
                for identifier, job in self.video_transcodes.items()
            },
            {
                identifier: (job.import_job, job.transcode_job)
                for identifier, job in self.video_hls_materializations.items()
            },
        )
        return self

    def configuration_sha256(self) -> str:
        payload = self.model_dump(mode="json", exclude={"batch_id"})
        encoded = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return get_bytes_hash(encoded)

    def receipt_target_plan(self) -> list[tuple[str, list[str]]]:
        return native.plan_workflow_receipt_targets(
            list(self.video_imports),
            list(self.report_imports),
            list(self.video_transcodes),
            list(self.video_hls_materializations),
        )


class ReceiptProvenance(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_id: str = Field(min_length=1, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    attempt: int = Field(ge=1)
    config_sha256: str = Field(pattern=_SHA256_PATTERN)
    started_at: datetime
    completed_at: datetime
    duration_seconds: float = Field(ge=0)

    @field_validator("started_at", "completed_at")
    @classmethod
    def require_utc_timestamp(cls, value: datetime) -> datetime:
        native.validate_workflow_utc_timestamp(value)
        return value

    @model_validator(mode="after")
    def validate_timestamp_order(self) -> "ReceiptProvenance":
        native.validate_workflow_timestamp_order(self.started_at, self.completed_at)
        return self


class ImportReceipt(ReceiptProvenance):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.1"] = "1.1"
    job_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    media_type: Literal["video", "report"]
    preflight_source_sha256: str = Field(pattern=_SHA256_PATTERN)
    database_id: int = Field(ge=1)
    published_content_sha256: str = Field(pattern=_SHA256_PATTERN)
    retry_requested: bool


class VideoTranscodeReceipt(ReceiptProvenance):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.1"] = "1.1"
    job_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    stage: Literal["video_transcode"] = "video_transcode"
    video_id: int = Field(ge=1)
    status: Literal[
        "changed",
        "dry_run",
        "skipped_not_smaller",
        "skipped_same_hash",
    ]
    previous_processed_sha256: str = Field(pattern=_SHA256_PATTERN)
    candidate_processed_sha256: str | None = Field(
        default=None,
        pattern=_SHA256_PATTERN,
    )
    published_processed_sha256: str = Field(pattern=_SHA256_PATTERN)
    old_size: int = Field(ge=0)
    new_size: int = Field(ge=0)
    detail: str

    @model_validator(mode="after")
    def validate_generation_transition(self) -> "VideoTranscodeReceipt":
        native.validate_workflow_transcode_transition(
            self.status,
            self.previous_processed_sha256,
            self.published_processed_sha256,
            self.candidate_processed_sha256,
        )
        return self


class VideoHlsReceipt(ReceiptProvenance):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1.1"] = "1.1"
    job_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
    stage: Literal["video_hls_materialization"] = "video_hls_materialization"
    video_id: int = Field(ge=1)
    artifact_kind: Literal["raw", "processed"]
    source_generation_sha256: str = Field(pattern=_SHA256_PATTERN)
    status: Literal["materialized", "already_ready"]
    key_id: str
    playlist_relative_path: str
    segment_directory_relative_path: str
    segment_count: int = Field(ge=0)
    detail: str


class ResolvedVideoReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    video_id: int = Field(ge=1)
    source_video_hash: str | None = None
    processed_video_hash: str | None = None


class _PersistedVideoReference(Protocol):
    @property
    def raw_video_hash(self) -> object: ...

    @property
    def processed_video_hash(self) -> object: ...


def configure_django(configured_settings_module: str | None) -> None:
    environment_settings_module = os.environ.get("DJANGO_SETTINGS_MODULE")
    if (
        configured_settings_module is not None
        and environment_settings_module is not None
        and environment_settings_module != configured_settings_module
    ):
        raise RuntimeError(
            "Configured django_settings_module conflicts with DJANGO_SETTINGS_MODULE."
        )

    settings_module = configured_settings_module or environment_settings_module
    if settings_module is None:
        raise RuntimeError(
            "Set django_settings_module in config/imports.yaml or export "
            "DJANGO_SETTINGS_MODULE."
        )

    os.environ["DJANGO_SETTINGS_MODULE"] = settings_module
    import django

    django.setup()


@dataclass(frozen=True)
class StageLifecycle:
    started_at: datetime
    started_monotonic: float

    def duration_seconds(self) -> float:
        return time.monotonic() - self.started_monotonic


def _write_stage_events(path: Path, events: list[dict[str, object]]) -> None:
    payload = f"{json.dumps(events, sort_keys=True, separators=(',', ':'))}\n".encode(
        "utf-8"
    )
    atomic_write_file(
        destination=path,
        content=(payload,),
        required_bytes=len(payload),
        file_mode=0o600,
        dir_mode=0o700,
    )


@contextmanager
def stage_lifecycle(
    *,
    path: Path | None,
    stage: Literal[
        "video_import",
        "report_import",
        "video_transcode",
        "video_hls_materialization",
    ],
    job_id: str,
    batch_id: str | None,
    attempt: int,
    config_sha256: str | None,
) -> Generator[StageLifecycle]:
    """
    Persist a private atomic lifecycle journal for one Snakemake stage.

    The journal intentionally excludes source paths, service exception text,
    and patient-derived values. A terminal journal retains the start event and
    exactly one success or failure event.
    """
    lifecycle = StageLifecycle(
        started_at=datetime.now(timezone.utc),
        started_monotonic=time.monotonic(),
    )
    resolved_batch_id = batch_id or f"direct-{job_id}"
    start_event: dict[str, object] = {
        "schema_version": "1.0",
        "event": "stage_started",
        "stage": stage,
        "job_id": job_id,
        "batch_id": resolved_batch_id,
        "attempt": attempt,
        "started_at": lifecycle.started_at.isoformat(),
    }
    if config_sha256 is not None:
        start_event["config_sha256"] = config_sha256
    events = [start_event]
    if path is not None:
        log_path = Path(path)
        ensure_directory(log_path.parent, dir_mode=0o700)
        _write_stage_events(log_path, events)
        set_path_mode(log_path, 0o600)
    try:
        yield lifecycle
    except BaseException as exc:
        events.append(
            {
                "schema_version": "1.0",
                "event": "stage_failed",
                "stage": stage,
                "job_id": job_id,
                "batch_id": resolved_batch_id,
                "attempt": attempt,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "duration_seconds": lifecycle.duration_seconds(),
                "error_type": type(exc).__name__,
            }
        )
        if path is not None:
            _write_stage_events(Path(path), events)
        raise
    else:
        events.append(
            {
                "schema_version": "1.0",
                "event": "stage_succeeded",
                "stage": stage,
                "job_id": job_id,
                "batch_id": resolved_batch_id,
                "attempt": attempt,
                "completed_at": datetime.now(timezone.utc).isoformat(),
                "duration_seconds": lifecycle.duration_seconds(),
            }
        )
        if path is not None:
            _write_stage_events(Path(path), events)


def configure_stage_threads(
    *,
    allocated_threads: int,
    resources: RuleResources,
) -> int:
    """
    Align native and external-library pools with Snakemake's CPU allocation.

    Snakemake can reduce ``threads`` to the available cores, so every inner
    pool is capped by the effective value visible to the running rule.
    """
    try:
        rust_workers, ffmpeg_threads = native.plan_workflow_stage_threads(
            allocated_threads, resources.rust_workers, resources.ffmpeg_threads
        )
    except native.NativeValidationError as error:
        # Stage events publish the Python exception class name.
        raise ValueError(str(error)) from None
    os.environ["RAYON_NUM_THREADS"] = str(rust_workers)
    os.environ["LX_ANNOTATE_HLS_FFMPEG_THREADS"] = str(ffmpeg_threads)
    os.environ["OMP_NUM_THREADS"] = str(allocated_threads)
    os.environ["MKL_NUM_THREADS"] = str(allocated_threads)
    return rust_workers


def require_source(expected_source: Path, snakemake_source: str) -> Path:
    source = Path(snakemake_source)
    if source.resolve() != expected_source.resolve():
        raise RuntimeError("Snakemake input does not match the validated job source.")
    if source.is_symlink():
        raise RuntimeError(f"Import source must not be a symbolic link: {source}")
    if not source.is_file():
        raise FileNotFoundError(f"Import source is not a regular file: {source}")
    return source


def _require_video_reference(error: str | None) -> None:
    if error is not None:
        raise RuntimeError(error)


def video_upstream_receipt_inputs(
    directory: Path, job: VideoTranscodeJob | VideoHlsMaterializationJob
) -> list[str]:
    target = native.plan_workflow_upstream_receipt_target(
        job.import_job, job.transcode_job
    )
    return [] if target is None else [str(directory / target)]


def read_upstream_video_reference(
    paths: list[str],
    *,
    import_job: str | None,
    transcode_job: str | None,
) -> ResolvedVideoReference:
    _require_video_reference(
        native.workflow_video_reference_input_error(False, len(paths))
    )
    path = paths[0]
    payload = Path(path).read_text(encoding="utf-8")
    receipt_plan = native.plan_workflow_upstream_receipt(import_job, transcode_job)
    if receipt_plan is None:
        raise RuntimeError("Upstream receipt has no configured stage identity.")
    stage, expected_job = receipt_plan
    if stage == "import":
        try:
            receipt = ImportReceipt.model_validate_json(payload)
        except ValueError as exc:
            raise RuntimeError(f"Invalid video import receipt schema: {path}") from exc
        _require_video_reference(
            native.workflow_upstream_receipt_error(
                True, receipt.media_type, receipt.job_id, expected_job, path
            )
        )
        return ResolvedVideoReference(
            video_id=receipt.database_id,
            source_video_hash=receipt.published_content_sha256,
        )
    try:
        transcode_receipt = VideoTranscodeReceipt.model_validate_json(payload)
    except ValueError as exc:
        raise RuntimeError(f"Invalid video transcode receipt schema: {path}") from exc
    _require_video_reference(
        native.workflow_upstream_receipt_error(
            False,
            transcode_receipt.status,
            transcode_receipt.job_id,
            expected_job,
            path,
        )
    )
    return ResolvedVideoReference(
        video_id=transcode_receipt.video_id,
        processed_video_hash=transcode_receipt.published_processed_sha256,
    )


def resolve_video_reference(
    job: _VideoReference,
    upstream_paths: list[str],
) -> ResolvedVideoReference:
    if job.video_id is not None:
        _require_video_reference(
            native.workflow_video_reference_input_error(True, len(upstream_paths))
        )
        return ResolvedVideoReference(video_id=job.video_id)
    return read_upstream_video_reference(
        upstream_paths,
        import_job=job.import_job,
        transcode_job=job.transcode_job,
    )


def assert_video_reference_is_current(
    video: _PersistedVideoReference,
    reference: ResolvedVideoReference,
) -> None:
    _require_video_reference(
        native.workflow_current_generation_error(
            reference.source_video_hash,
            reference.processed_video_hash,
            lambda: str(video.raw_video_hash),
            lambda: str(video.processed_video_hash or ""),
        )
    )


def completed_receipt(
    *,
    job_id: str,
    media_type: Literal["video", "report"],
    preflight_source_sha256: str,
    database_id: int,
    published_content_sha256: str,
    retry_requested: bool,
    provenance: ReceiptProvenance,
) -> ImportReceipt:
    return ImportReceipt(
        job_id=job_id,
        media_type=media_type,
        preflight_source_sha256=preflight_source_sha256,
        database_id=database_id,
        published_content_sha256=published_content_sha256,
        retry_requested=retry_requested,
        **provenance.model_dump(),
    )


def receipt_provenance(
    *,
    batch_id: str | None,
    config_sha256: str | None,
    attempt: int,
    job_id: str,
    job_payload: object,
    started_at: datetime,
    duration_seconds: float,
) -> ReceiptProvenance:
    completed_at = datetime.now(timezone.utc)
    resolved_batch_id = batch_id or f"direct-{job_id}"
    if config_sha256 is None:
        encoded = json.dumps(
            job_payload,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        config_sha256 = get_bytes_hash(encoded)
    return ReceiptProvenance(
        batch_id=resolved_batch_id,
        attempt=attempt,
        config_sha256=config_sha256,
        started_at=started_at,
        completed_at=completed_at,
        duration_seconds=duration_seconds,
    )


def write_receipt(
    receipt: ImportReceipt | VideoTranscodeReceipt | VideoHlsReceipt,
    destination: Path,
) -> None:
    payload = f"{receipt.model_dump_json(indent=2)}\n".encode("utf-8")
    atomic_write_file(
        destination=destination,
        content=(payload,),
        required_bytes=len(payload),
        file_mode=0o600,
        dir_mode=0o700,
    )
