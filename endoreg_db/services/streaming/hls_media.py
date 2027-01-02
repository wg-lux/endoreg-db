from __future__ import annotations

import logging
import os
import stat
import subprocess
import threading
import time
from collections import deque
from collections.abc import Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import BinaryIO, Literal, Protocol, cast
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.db.models.fields.files import FieldFile
from django.utils import timezone
from lx_dtypes.models.contracts.video_provenance import VideoFrameTimeline

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.config.env import (
    get_ffmpeg_transcode_timeout_seconds,
)
from endoreg_db.exceptions import MediaOperationDeferred
from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.schemas.processed_video_cleanup import cleanup_receipts
from endoreg_db.schemas.video_storage import (
    FramePresentationTimestamp,
    VideoArtifactProbe,
)
from endoreg_db.services.jobs.error_handling import database_recovery_reason
from endoreg_db.services.streaming.hls_artifact_state import set_hls_artifact_status
from endoreg_db.services.video_files.source_hash import (
    verified_video_source_hash,
    video_source_hash_is_reusable,
)
from endoreg_db.services.video_files.streaming import get_active_raw_video_file
from endoreg_db.services.video_files.types import VideoArtifactKind
from endoreg_db.services.video_storage.frame_provenance import (
    encoder_provenance_args,
    persist_frame_provenance,
    read_encoder_provenance,
)
from endoreg_db.services.video_storage.hls_encoding import HlsEncodingProfileName
from endoreg_db.services.video_storage.validation import (
    assert_normalization_source_supported,
)
from endoreg_db.services.video_storage.workflow import (
    HlsEncodingProfile,
    VideoStorageNormalizationError,
    assert_hls_encoder_runtime_available,
    configured_hls_encoding_profile,
    configured_video_storage_profile,
    hls_encoding_profile_by_name,
    probe_video_artifact,
    probe_video_frame_timestamps,
)
from endoreg_db.utils import ffmpeg_wrapper
from endoreg_db.utils.encryption.encryption import decrypt_wrapped_key, load_master_key
from endoreg_db.utils.file_operations import (
    atomic_create_file,
    atomic_move_path,
    atomic_write_file,
    ensure_directory,
    safe_rmtree,
    safe_unlink_file,
    set_path_mode,
)
from endoreg_db.utils.hashs import get_file_hash
from endoreg_db.utils.media_urls import (
    build_video_hls_key_path,
    build_video_hls_segment_base_path,
)
from endoreg_db.utils.paths import (
    ensure_within_protected_media_root,
    ensure_within_runtime_root,
    get_runtime_paths,
    resolve_existing_protected_media_path,
    resolve_protected_media_path,
    to_protected_media_relative,
)
from endoreg_db.utils.rust_backend import (
    HlsPublicationAction,
    HlsReconciliationAction,
    HlsReservationAction,
    derive_hls_publication_action,
    derive_hls_reconciliation_action,
    derive_hls_reservation_action,
)
from endoreg_db.utils.video.command_construction import FFprobeInputPolicy
from endoreg_db.utils.video.encoding_standard import STANDARD_VIDEO_ENCODING
from endoreg_db.utils.workload_timing import (
    WorkloadOperation,
    WorkloadOutcome,
    WorkloadPhase,
    WorkloadQueue,
    WorkloadRetryBucket,
    WorkloadTaskFamily,
    emit_workload_timing,
    start_workload_timing,
)

logger = logging.getLogger(__name__)
_HLS_VALIDATION_ERRORS = (VideoStorageNormalizationError, ValueError)

HlsArtifactKind = Literal["raw", "processed"]
HLS_READY_STATUSES = frozenset({"materialized", "already_ready"})


def _emit_hls_workload_timing(
    *,
    started_at: float,
    phase: WorkloadPhase,
    outcome: WorkloadOutcome,
) -> None:
    emit_workload_timing(
        logger,
        started_at=started_at,
        operation=WorkloadOperation.HLS_MATERIALIZATION,
        phase=phase,
        outcome=outcome,
        task_family=WorkloadTaskFamily.VIDEO_HLS_MATERIALIZATION,
        queue=WorkloadQueue.FFMPEG_MEDIA,
        retry=WorkloadRetryBucket.UNKNOWN,
    )


def _hls_failure_outcome(error: BaseException) -> WorkloadOutcome:
    if isinstance(error, MediaOperationDeferred):
        return WorkloadOutcome.DEFERRED
    if isinstance(error, _HLS_VALIDATION_ERRORS):
        return WorkloadOutcome.VALIDATION_FAILED
    return WorkloadOutcome.FAILED


@contextmanager
def _timed_hls_phase(phase: WorkloadPhase) -> Generator[None, None, None]:
    started_at = start_workload_timing()
    outcome = WorkloadOutcome.COMPLETED
    try:
        yield
    except BaseException as exc:
        outcome = _hls_failure_outcome(exc)
        raise
    finally:
        _emit_hls_workload_timing(
            started_at=started_at,
            phase=phase,
            outcome=outcome,
        )


def hls_result_is_ready(status: object) -> bool:
    return str(status) in HLS_READY_STATUSES


HLS_CONTENT_KEY_BYTES = 16
HLS_IV_HEX_LENGTH = 32
HLS_DIRECTORY_MODE = 0o750
HLS_FILE_MODE = 0o640
HLS_TEMP_DIRECTORY_MODE = 0o700
HLS_TEMP_FILE_MODE = 0o600
HLS_KEY_WRAP_ALGORITHM = "AESGCM-master-wrap-v1"
HLS_KEY_WRAP_NONCE_BYTES = 12
HLS_MATERIALIZATION_STALE_GRACE_SECONDS = 60
HLS_SOURCE_CHUNK_BYTES = 1024 * 1024
FFMPEG_STDERR_TAIL_BYTES = 64 * 1024
FFMPEG_PROCESS_POLL_INTERVAL_SECONDS = 1.0
FFMPEG_OUTPUT_PROGRESS_WATCHDOG_SECONDS = 300.0
HLS_VIDEO_PROFILE = STANDARD_VIDEO_ENCODING.profile
HLS_VIDEO_PIXEL_FORMAT = STANDARD_VIDEO_ENCODING.pixel_format
HLS_VIDEO_COLOR_RANGE = STANDARD_VIDEO_ENCODING.color_range
HLS_FFMPEG_THREADS_ENV = "LX_ANNOTATE_HLS_FFMPEG_THREADS"
# Mirror of the native hls_in_flight_status vocabulary, verified at startup.
HLS_IN_FLIGHT_STATUSES = (
    VideoHlsArtifact.Status.QUEUED.value,
    VideoHlsArtifact.Status.MATERIALIZING.value,
    VideoHlsArtifact.Status.VALIDATED.value,
)

_HLS_KEY_WRAP_AAD_PREFIX = b"endoreg-db:hls-content-key:v1"


class HlsSourceMissing(FileNotFoundError):
    """The source for this delivery disappeared before the worker claim."""


class HlsAttemptSettledError(RuntimeError):
    """Another delivery already ended this fenced attempt; nothing is left to do."""


@dataclass(frozen=True)
class HlsMaterializationResult:
    video_id: int
    artifact_kind: HlsArtifactKind
    status: str
    key_id: str
    playlist_relative_path: str
    segment_directory_relative_path: str
    segment_count: int
    detail: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "video_id": self.video_id,
            "artifact_kind": self.artifact_kind,
            "status": self.status,
            "key_id": self.key_id,
            "playlist_relative_path": self.playlist_relative_path,
            "segment_directory_relative_path": self.segment_directory_relative_path,
            "segment_count": self.segment_count,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class _ArtifactSnapshot:
    artifact_id: int
    key_id: UUID
    playlist_relative_path: str
    segment_directory_relative_path: str
    source_file_name: str


@dataclass(frozen=True)
class _PreparedArtifact:
    artifact_id: int
    key_id: UUID
    encoding_profile_name: str
    should_materialize: bool
    publish_only: bool = False

    @classmethod
    def from_artifact(
        cls, artifact: VideoHlsArtifact, *, should_materialize: bool = False
    ) -> _PreparedArtifact:
        return cls(
            artifact_id=int(artifact.pk),
            key_id=artifact.key_id,
            encoding_profile_name=artifact.encoding_profile_name,
            should_materialize=should_materialize,
            publish_only=artifact.status == VideoHlsArtifact.Status.VALIDATED.value,
        )


@dataclass(frozen=True)
class HlsMaterializationDispatchReservation:
    artifact_id: int
    attempt_key_id: UUID
    artifact_kind: HlsArtifactKind
    status: Literal["queued", "promoted", "already_queued", "already_ready"]


@dataclass(frozen=True)
class HlsMaterializationDispatchResult:
    video_id: int
    artifact_kind: HlsArtifactKind
    status: Literal[
        "queued",
        "already_queued",
        "already_ready",
        "dispatch_failed",
    ]
    queue: str
    task_id: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "video_id": self.video_id,
            "artifact_kind": self.artifact_kind,
            "status": self.status,
            "queue": self.queue,
            "task_id": self.task_id,
        }


class _AsyncTaskResult(Protocol):
    id: object


class _HlsTaskDispatcher(Protocol):
    def apply_async(
        self,
        *,
        args: list[object],
        queue: str,
        routing_key: str,
        **options: int,
    ) -> _AsyncTaskResult: ...


@dataclass(frozen=True)
class _HlsSource:
    source_file_name: str
    field_file: FieldFile


@dataclass(frozen=True)
class _HlsTimelineValidation:
    expected_content_hash: str | None
    source_generation_id: UUID
    source_content_hash: str


@dataclass(frozen=True)
class _HlsOutputProgress:
    file_count: int
    total_bytes: int
    latest_mtime_ns: int


def coerce_hls_artifact_kind(value: object) -> VideoArtifactKind:
    """Parse the local, authenticated HTTP Live Streaming artifact kind."""
    try:
        return VideoArtifactKind(str(value).strip().lower())
    except ValueError as exc:
        raise ValueError(f"Unsupported HLS artifact kind: {value!r}") from exc


def _field_file_has_name(field_file: object) -> bool:
    return isinstance(getattr(field_file, "name", None), str) and bool(
        getattr(field_file, "name", "")
    )


def _source_field_file(
    video: VideoFile,
    artifact_kind: VideoArtifactKind,
) -> FieldFile:
    if artifact_kind == VideoArtifactKind.PROCESSED:
        field_file = getattr(video, "processed_file", None)
        if not _field_file_has_name(field_file):
            raise FileNotFoundError("Video has no processed source file for HLS")
        return cast(FieldFile, field_file)

    try:
        field_file = get_active_raw_video_file(video)
    except ValueError as exc:
        raise FileNotFoundError("Video has no active raw source file for HLS") from exc
    if not _field_file_has_name(field_file):
        raise FileNotFoundError("Video has no active raw source file for HLS")
    return field_file


def resolve_hls_source(
    video: VideoFile, artifact_kind: VideoArtifactKind
) -> _HlsSource:
    field_file = _source_field_file(video, artifact_kind)
    return _HlsSource(
        source_file_name=str(field_file.name),
        field_file=field_file,
    )


def check_hls_source_readable(video: VideoFile, kind: VideoArtifactKind) -> None:
    """Authenticate the first encrypted chunk. The worker verifies the full generation."""
    source = resolve_hls_source(video, kind)
    field = source.field_file
    ensure_within_protected_media_root(field.path)
    if not video_source_hash_is_reusable(field) or not stat.S_ISREG(
        Path(field.path).lstat().st_mode
    ):
        raise VideoStorageNormalizationError("Invalid encrypted HLS source")
    with _open_hls_source(source) as stream:
        if not stream.read(1):
            raise VideoStorageNormalizationError("Empty HLS source")


def _source_content_hash(source: _HlsSource) -> str:
    return verified_video_source_hash(source.field_file)


def _hls_source_identity(
    video: VideoFile,
    artifact_kind: VideoArtifactKind,
) -> tuple[str, UUID]:
    expected_content_hash = (
        str(video.processed_video_hash or "").strip()
        if artifact_kind == VideoArtifactKind.PROCESSED
        else str(video.raw_video_hash or "").strip()
    )
    generation_basis = expected_content_hash or str(video.raw_video_hash or "").strip()
    source_generation_id = (
        uuid5(
            NAMESPACE_URL,
            f"endoreg-db:hls:{artifact_kind.value}:{generation_basis}",
        )
        if generation_basis
        else uuid4()
    )
    return expected_content_hash, source_generation_id


def resolve_hls_timeline_validation(
    video: VideoFile,
    artifact_kind: VideoArtifactKind,
) -> _HlsTimelineValidation:
    expected_content_hash, source_generation_id = _hls_source_identity(
        video, artifact_kind
    )
    return _HlsTimelineValidation(
        expected_content_hash=expected_content_hash or None,
        source_generation_id=source_generation_id,
        source_content_hash=expected_content_hash or "",
    )


def _key_wrap_aad(
    *,
    video_id: int,
    artifact_kind: VideoArtifactKind,
    key_id: UUID,
) -> bytes:
    return (
        _HLS_KEY_WRAP_AAD_PREFIX
        + f":video={video_id}:kind={artifact_kind.value}:key={key_id}".encode("ascii")
    )


def _wrap_hls_content_key(
    *,
    cek: bytes,
    video_id: int,
    artifact_kind: VideoArtifactKind,
    key_id: UUID,
) -> tuple[bytes, bytes]:
    if len(cek) != HLS_CONTENT_KEY_BYTES:
        raise ValueError("HLS content encryption key must be 16 bytes")
    nonce = os.urandom(HLS_KEY_WRAP_NONCE_BYTES)
    ciphertext = AESGCM(load_master_key()).encrypt(
        nonce,
        cek,
        _key_wrap_aad(
            video_id=video_id,
            artifact_kind=artifact_kind,
            key_id=key_id,
        ),
    )
    return ciphertext, nonce


def unwrap_hls_content_key(artifact: VideoHlsArtifact) -> bytes:
    if artifact.status != VideoHlsArtifact.Status.READY.value:
        raise ValueError("HLS artifact is not ready")
    if artifact.key_wrap_algorithm != HLS_KEY_WRAP_ALGORITHM:
        raise ValueError(
            f"Unsupported HLS key wrap algorithm: {artifact.key_wrap_algorithm}"
        )
    if artifact.key_ciphertext is None or artifact.key_nonce is None:
        raise ValueError("HLS artifact has no stored content key")

    artifact_kind = coerce_hls_artifact_kind(artifact.artifact_kind)
    plaintext = decrypt_wrapped_key(
        bytes(artifact.key_nonce),
        bytes(artifact.key_ciphertext),
        _key_wrap_aad(
            video_id=int(artifact.video_id),
            artifact_kind=artifact_kind,
            key_id=artifact.key_id,
        ),
    )
    if len(plaintext) != HLS_CONTENT_KEY_BYTES:
        raise ValueError("Stored HLS content key has invalid length")
    return plaintext


def hls_uses_active_master_key(artifact: VideoHlsArtifact) -> bool:
    """Authenticate key ownership without returning or logging content key bytes."""
    from cryptography.exceptions import InvalidTag

    if artifact.key_wrap_algorithm != HLS_KEY_WRAP_ALGORITHM:
        raise ValueError("Unsupported HLS key wrap algorithm")
    if artifact.key_ciphertext is None or artifact.key_nonce is None:
        raise ValueError("HLS artifact has no stored content key")
    aad = _key_wrap_aad(
        video_id=int(artifact.video_id),
        artifact_kind=coerce_hls_artifact_kind(artifact.artifact_kind),
        key_id=artifact.key_id,
    )
    try:
        plaintext = AESGCM(load_master_key()).decrypt(
            bytes(artifact.key_nonce), bytes(artifact.key_ciphertext), aad
        )
    except InvalidTag:
        # Unknown or corrupt keys must fail, not be classified as retiring.
        decrypt_wrapped_key(
            bytes(artifact.key_nonce), bytes(artifact.key_ciphertext), aad
        )
        return False
    if len(plaintext) != HLS_CONTENT_KEY_BYTES:
        raise ValueError("Stored HLS content key has invalid length")
    return True


def _artifact_snapshot(artifact: VideoHlsArtifact) -> _ArtifactSnapshot:
    return _ArtifactSnapshot(
        artifact_id=int(artifact.pk),
        key_id=artifact.key_id,
        playlist_relative_path=artifact.playlist_relative_path,
        segment_directory_relative_path=artifact.segment_directory_relative_path,
        source_file_name=artifact.source_file_name,
    )


def _mark_artifact_failed(
    *,
    artifact_id: int,
    expected_key_id: UUID | None = None,
    expected_status: str | None = None,
    error_code: str = VideoHlsArtifact.ErrorCode.MATERIALIZATION_FAILED,
) -> bool:
    with transaction.atomic():
        artifact = VideoHlsArtifact.objects.select_for_update().get(pk=artifact_id)
        if expected_key_id is not None and artifact.key_id != expected_key_id:
            logger.warning(
                "Ignored stale HLS failure update: artifact=%s expected_key=%s current_key=%s",
                artifact_id,
                expected_key_id,
                artifact.key_id,
            )
            return False
        if expected_status is not None and artifact.status != expected_status:
            logger.warning(
                "Ignored HLS failure update from non-owner state: artifact=%s expected_status=%s current_status=%s",
                artifact_id,
                expected_status,
                artifact.status,
            )
            return False
        if not set_hls_artifact_status(artifact, VideoHlsArtifact.Status.FAILED):
            logger.warning(
                "Ignored HLS failure update for final artifact: artifact=%s current_status=%s",
                artifact_id,
                artifact.status,
            )
            return False
        artifact.key_ciphertext = None
        artifact.key_nonce = None
        artifact.iv_hex = ""
        artifact.playlist_relative_path = ""
        artifact.segment_directory_relative_path = ""
        artifact.segment_count = 0
        artifact.last_error = VideoHlsArtifact.ErrorCode(error_code).value
        artifact.error_code = error_code
        artifact.save(
            update_fields=[
                "status",
                "key_ciphertext",
                "key_nonce",
                "iv_hex",
                "playlist_relative_path",
                "segment_directory_relative_path",
                "segment_count",
                "last_error",
                "error_code",
                "updated_at",
            ]
        )
        return True


def hls_materialization_stale_before() -> datetime:
    return timezone.now() - timedelta(
        seconds=get_ffmpeg_transcode_timeout_seconds()
        + HLS_MATERIALIZATION_STALE_GRACE_SECONDS
    )


def hls_materialization_is_active(*, video_id: int, key_id: str) -> bool:
    """Inspect the fenced owner without reopening or hashing protected media."""
    return VideoHlsArtifact.objects.filter(
        video_id=video_id,
        key_id=UUID(key_id),
        status=VideoHlsArtifact.Status.MATERIALIZING.value,
        updated_at__gt=hls_materialization_stale_before(),
    ).exists()


def hls_attempt_is_settled(*, artifact_id: int, key_id: UUID) -> bool:
    """Return whether this exact fenced attempt already ended without output.

    READY is excluded so redelivery still completes post-publication cleanup.
    Unknown attempts are excluded so ownership checks still reject them.
    """
    return VideoHlsArtifact.objects.filter(
        pk=artifact_id,
        key_id=key_id,
        status__in=(
            VideoHlsArtifact.Status.FAILED.value,
            VideoHlsArtifact.Status.SUPERSEDED.value,
        ),
    ).exists()


def _recover_stale_in_flight_artifact(
    artifact: VideoHlsArtifact,
    *,
    video_id: int,
    artifact_kind: VideoArtifactKind,
) -> bool:
    action = derive_hls_reconciliation_action(
        status=str(artifact.status),
        is_stale=artifact.updated_at <= hls_materialization_stale_before(),
    )
    if action is not HlsReconciliationAction.FAIL_AND_CLEANUP:
        return False

    stale_status = str(artifact.status)
    if not _mark_artifact_failed(
        artifact_id=int(artifact.pk),
        expected_key_id=artifact.key_id,
        expected_status=stale_status,
        error_code=VideoHlsArtifact.ErrorCode.STALE_ATTEMPT.value,
    ):
        return False
    logger.warning(
        "Recovered stale HLS attempt: video=%s kind=%s artifact=%s previous_status=%s",
        video_id,
        artifact_kind.value,
        artifact.pk,
        stale_status,
    )
    stale_key_id = artifact.key_id
    stale_video_id = int(video_id)
    transaction.on_commit(
        lambda: cleanup_transient_hls_artifact(
            video_id=stale_video_id,
            key_id=stale_key_id,
        )
    )
    return True


def _matches_hls_source(
    artifact: VideoHlsArtifact,
    *,
    source_file_name: str,
    source_generation_id: UUID,
    source_content_hash: str,
) -> bool:
    """Match the canonical source identity shared by dispatch, claim and playback."""
    return (
        artifact.source_file_name == source_file_name
        and artifact.source_generation_id == source_generation_id
        and artifact.source_content_hash == source_content_hash
    )


def reserve_hls_materialization_dispatch(
    *,
    video_id: int,
    artifact_kind: object = VideoArtifactKind.PROCESSED,
    force: bool = False,
    bulk_backfill: bool = False,
) -> HlsMaterializationDispatchReservation:
    """Atomically reserve one HLS task per video and artifact kind."""
    parsed_kind = coerce_hls_artifact_kind(artifact_kind)
    encoding_profile = configured_hls_encoding_profile()
    source_video = VideoFile.objects.get(pk=int(video_id))
    source_ref = resolve_hls_source(source_video, parsed_kind)
    source_file_name = source_ref.source_file_name
    source_content_hash = _source_content_hash(source_ref)
    source_generation_id = resolve_hls_timeline_validation(
        source_video, parsed_kind
    ).source_generation_id
    with transaction.atomic():
        video = VideoFile.objects.select_for_update().get(pk=int(video_id))
        artifacts = video.hls_artifacts.select_for_update().filter(
            artifact_kind=parsed_kind.value,
        )
        active = artifacts.filter(status__in=HLS_IN_FLIGHT_STATUSES).first()
        ready = artifacts.filter(status=VideoHlsArtifact.Status.READY.value).first()
        ready_matches_source = bool(
            ready is not None
            and _matches_hls_source(
                ready,
                source_file_name=source_file_name,
                source_generation_id=source_generation_id,
                source_content_hash=source_content_hash,
            )
            and _has_supported_encoding_profile(ready)
            and _ready_artifact_paths_exist(ready)
        )
        active_status = str(active.status) if active is not None else ""
        active_is_stale = bool(
            active is not None
            and active.updated_at <= hls_materialization_stale_before()
        )
        action = derive_hls_reservation_action(
            active_status=active_status,
            active_is_stale=active_is_stale,
            ready_matches_source=ready_matches_source,
            force=force,
        )
        match action:
            case HlsReservationAction.ALREADY_IN_FLIGHT:
                if active is None:
                    raise RuntimeError("native HLS reservation saw no in-flight row")
                promoted = bool(
                    not bulk_backfill
                    and active.bulk_backfill
                    and active_status == VideoHlsArtifact.Status.QUEUED.value
                )
                if promoted:
                    # The row lock admits one promotion for repeated polling.
                    VideoHlsArtifact.objects.filter(pk=active.pk).update(
                        bulk_backfill=False
                    )
                return HlsMaterializationDispatchReservation(
                    artifact_id=int(active.pk),
                    attempt_key_id=active.key_id,
                    artifact_kind=parsed_kind.value,
                    status="promoted" if promoted else "already_queued",
                )
            case HlsReservationAction.ALREADY_READY:
                if ready is None:
                    raise RuntimeError("native HLS reservation saw no ready row")
                return HlsMaterializationDispatchReservation(
                    artifact_id=int(ready.pk),
                    attempt_key_id=ready.key_id,
                    artifact_kind=parsed_kind.value,
                    status="already_ready",
                )
            case HlsReservationAction.QUEUE:
                if active is not None and active_is_stale:
                    _recover_stale_in_flight_artifact(
                        active,
                        video_id=int(video.pk),
                        artifact_kind=parsed_kind,
                    )
        return _queue_hls_attempt(
            video_id=video_id,
            kind=parsed_kind,
            source_file_name=source_file_name,
            source_generation_id=source_generation_id,
            source_content_hash=source_content_hash,
            profile=encoding_profile.name.value,
            bulk_backfill=bulk_backfill,
        )


def _queue_hls_attempt(
    *,
    video_id: int,
    kind: VideoArtifactKind,
    source_file_name: str,
    source_generation_id: UUID,
    source_content_hash: str,
    profile: str,
    bulk_backfill: bool,
) -> HlsMaterializationDispatchReservation:
    artifact = VideoHlsArtifact.objects.create(
        video_id=video_id,
        artifact_kind=kind.value,
        status=VideoHlsArtifact.Status.QUEUED.value,
        source_file_name=source_file_name,
        source_generation_id=source_generation_id,
        source_content_hash=source_content_hash,
        encoding_profile_name=profile,
        bulk_backfill=bulk_backfill,
    )
    return HlsMaterializationDispatchReservation(
        artifact_id=int(artifact.pk),
        attempt_key_id=artifact.key_id,
        artifact_kind=kind.value,
        status="queued",
    )


def recover_stale_hls_dispatches() -> dict[str, int]:
    """Recover lost broker publications without claiming work owned by an encoder."""
    counts = {"queued": 0, "dispatch_failed": 0}
    stale = VideoHlsArtifact.objects.filter(
        status=VideoHlsArtifact.Status.QUEUED,
        updated_at__lte=hls_materialization_stale_before(),
    )
    # Do not keep database locks across broker I/O. Both the scan and the
    # replacement are bounded, even when a prior dispatcher crashed mid-batch.
    candidates = stale.order_by("updated_at", "pk").values_list(
        "video_id", "pk", "key_id"
    )[:25]
    for video_id, artifact_id, key_id in candidates:
        queue = _hls_dispatch_queue()
        with transaction.atomic(durable=True):
            if (
                not VideoFile.objects.select_for_update(skip_locked=True)
                .filter(pk=video_id)
                .exists()
            ):
                continue
            attempt = (
                stale.select_for_update(skip_locked=True)
                .filter(pk=artifact_id, key_id=key_id)
                .first()
            )
            if attempt is None:
                continue
            kind = coerce_hls_artifact_kind(attempt.artifact_kind)
            if not _recover_stale_in_flight_artifact(
                attempt, video_id=video_id, artifact_kind=kind
            ):
                continue
            # Preserve the reserved generation. Only a worker may verify and
            # claim it, and changed source bytes must still fail admission.
            replacement = _queue_hls_attempt(
                video_id=video_id,
                kind=kind,
                source_file_name=attempt.source_file_name,
                source_generation_id=attempt.source_generation_id,
                source_content_hash=attempt.source_content_hash,
                profile=attempt.encoding_profile_name,
                bulk_backfill=attempt.bulk_backfill,
            )
        result = _publish_hls_reservation(
            replacement,
            video_id=video_id,
            queue=queue,
            bulk_backfill=attempt.bulk_backfill,
            force=False,
            task_dispatcher=None,
        )
        counts[result.status] += 1
    return counts


def mark_hls_materialization_dispatch_failed(
    *,
    artifact_id: int,
    expected_key_id: UUID,
    error: str,
) -> None:
    """Release only this queued attempt. Never persist broker exception text."""
    del error  # Compatibility with existing dispatch callers.
    _mark_artifact_failed(
        artifact_id=artifact_id,
        expected_key_id=expected_key_id,
        expected_status=VideoHlsArtifact.Status.QUEUED.value,
        error_code=VideoHlsArtifact.ErrorCode.DISPATCH_FAILED.value,
    )


def dispatch_video_hls_materialization(
    *,
    video_id: int,
    artifact_kind: object = VideoArtifactKind.PROCESSED,
    force: bool = False,
    bulk_backfill: bool = False,
    task_dispatcher: _HlsTaskDispatcher | None = None,
) -> HlsMaterializationDispatchResult:
    """Reserve and dispatch one bounded HLS task for an authenticated demand.

    Demand for a video still waiting in a bulk backfill publishes one extra
    delivery at playback priority for the same fenced attempt. Whichever
    delivery runs second finds the attempt claimed or settled.
    """
    parsed_kind = coerce_hls_artifact_kind(artifact_kind)
    queue = _hls_dispatch_queue()
    reservation = reserve_hls_materialization_dispatch(
        video_id=int(video_id),
        artifact_kind=parsed_kind,
        force=force,
        bulk_backfill=bulk_backfill,
    )
    return _publish_hls_reservation(
        reservation,
        video_id=video_id,
        queue=queue,
        bulk_backfill=bulk_backfill,
        force=force,
        task_dispatcher=task_dispatcher,
    )


def _hls_dispatch_queue() -> str:
    from endoreg_db.services.jobs.heavy_jobs import (
        HeavyJobKind,
        ensure_secure_transport_for_job_kind,
        queue_for_job_kind,
    )

    job_kind = HeavyJobKind.VIDEO_HLS_MATERIALIZATION
    ensure_secure_transport_for_job_kind(job_kind)
    return queue_for_job_kind(job_kind)


def _publish_hls_reservation(
    reservation: HlsMaterializationDispatchReservation,
    *,
    video_id: int,
    queue: str,
    bulk_backfill: bool,
    force: bool,
    task_dispatcher: _HlsTaskDispatcher | None,
) -> HlsMaterializationDispatchResult:
    from endoreg_db.services.jobs.heavy_jobs import MediaJobPriority

    promoted = reservation.status == "promoted"
    if reservation.status == "already_queued" or reservation.status == "already_ready":
        return HlsMaterializationDispatchResult(
            video_id=int(video_id),
            artifact_kind=reservation.artifact_kind,
            status=reservation.status,
            queue=queue,
        )

    dispatcher = task_dispatcher
    if dispatcher is None:
        from endoreg_db.tasks import video_hls_materialization

        dispatcher = cast(_HlsTaskDispatcher, video_hls_materialization)
    try:
        # Kombu Redis drains priority 0 before 9. Keep demand on the default
        # queue tier and leave transports with different ordering unchanged.
        options: dict[str, int] = {}
        if bulk_backfill and urlsplit(str(settings.CELERY_BROKER_URL)).scheme in {
            "redis",
            "rediss",
            "redis+socket",
        }:
            options["priority"] = MediaJobPriority.BULK_BACKFILL.value
        async_result = dispatcher.apply_async(
            args=[
                int(video_id),
                reservation.artifact_kind,
                bool(force),
                reservation.artifact_id,
                str(reservation.attempt_key_id),
            ],
            queue=queue,
            routing_key=queue,
            **options,
        )
    except Exception as exc:
        if promoted:
            # The bulk delivery is still queued; let the next poll retry.
            VideoHlsArtifact.objects.filter(
                pk=reservation.artifact_id,
                status=VideoHlsArtifact.Status.QUEUED.value,
            ).update(bulk_backfill=True)
        else:
            mark_hls_materialization_dispatch_failed(
                artifact_id=reservation.artifact_id,
                expected_key_id=reservation.attempt_key_id,
                error="Celery HLS dispatch failed",
            )
        from endoreg_db.utils.structured_logging import (
            emit_structured_event,
            hash_identifier,
        )

        emit_structured_event(
            logger,
            "video.hls_dispatch_failed",
            level=logging.ERROR,
            video_id_sha256=hash_identifier(video_id),
            artifact_kind=reservation.artifact_kind,
            artifact_id_sha256=hash_identifier(reservation.artifact_id),
            error_type=type(exc).__name__,
            retryable=True,
        )
        return HlsMaterializationDispatchResult(
            video_id=int(video_id),
            artifact_kind=reservation.artifact_kind,
            status="already_queued" if promoted else "dispatch_failed",
            queue=queue,
        )
    return HlsMaterializationDispatchResult(
        video_id=int(video_id),
        artifact_kind=reservation.artifact_kind,
        status="already_queued" if promoted else "queued",
        queue=queue,
        task_id=str(async_result.id),
    )


def _prepare_reserved_artifact(
    artifact: VideoHlsArtifact | None,
    *,
    expected_key_id: UUID | None,
    source_file_name: str,
    source_generation_id: UUID,
    source_content_hash: str,
    requested_encoding_profile_name: str,
    video_id: int,
    artifact_kind: VideoArtifactKind,
) -> _PreparedArtifact | None:
    """Validate a fenced HTTP Live Streaming attempt before the common claim path."""
    if artifact is None or artifact.key_id != expected_key_id:
        raise RuntimeError("HLS task does not own the reserved attempt")
    if (
        not _matches_hls_source(
            artifact,
            source_file_name=source_file_name,
            source_generation_id=source_generation_id,
            source_content_hash=source_content_hash,
        )
        or artifact.encoding_profile_name != requested_encoding_profile_name
    ):
        raise RuntimeError("HLS reserved source identity changed before claim")
    if artifact.status == VideoHlsArtifact.Status.READY.value:
        if not _ready_artifact_paths_exist(artifact):
            raise RuntimeError("Completed HLS reservation artifacts are missing")
        return _PreparedArtifact.from_artifact(artifact)
    if artifact.status == VideoHlsArtifact.Status.MATERIALIZING.value:
        if artifact.updated_at > hls_materialization_stale_before():
            return _PreparedArtifact.from_artifact(artifact)
        logger.warning(
            "Reclaiming stale HLS delivery with matching attempt identity: video=%s kind=%s artifact=%s",
            video_id,
            artifact_kind.value,
            artifact.pk,
        )
        # The same fenced attempt may resume after its heartbeat became
        # stale: the common claim path refreshes its wrapped key material
        # and timestamp (materializing -> materializing is a native reclaim).
        return None
    if artifact.status == VideoHlsArtifact.Status.VALIDATED.value:
        return _PreparedArtifact.from_artifact(artifact)
    if artifact.status not in {
        VideoHlsArtifact.Status.QUEUED.value,
        VideoHlsArtifact.Status.MATERIALIZING.value,
    }:
        raise RuntimeError("HLS reserved attempt is no longer active")
    return None


def _reusable_hls_artifact(
    artifacts: QuerySet[VideoHlsArtifact],
    ready: VideoHlsArtifact | None,
    *,
    source_file_name: str,
    source_generation_id: UUID,
    source_content_hash: str,
    requested_encoding_profile_name: str,
) -> VideoHlsArtifact | None:
    """Reuse ready output or a deterministic failure for this exact source/profile."""
    if (
        ready is not None
        and _ready_artifact_paths_exist(ready)
        and _matches_hls_source(
            ready,
            source_file_name=source_file_name,
            source_generation_id=source_generation_id,
            source_content_hash=source_content_hash,
        )
        and _has_supported_encoding_profile(ready)
    ):
        return ready
    return artifacts.filter(
        status=VideoHlsArtifact.Status.FAILED.value,
        error_code=VideoHlsArtifact.ErrorCode.VALIDATION_FAILED.value,
        source_file_name=source_file_name,
        source_generation_id=source_generation_id,
        source_content_hash=source_content_hash,
        encoding_profile_name=requested_encoding_profile_name,
    ).first()


def _prepare_artifact_record(
    *,
    video_id: int,
    artifact_kind: VideoArtifactKind,
    source_file_name: str,
    source_generation_id: UUID,
    requested_encoding_profile_name: str,
    key_id: UUID,
    key_ciphertext: bytes,
    key_nonce: bytes,
    iv_hex: str,
    force: bool,
    source_content_hash: str = "",
    reserved_artifact_id: int | None = None,
    expected_reservation_key_id: UUID | None = None,
    claim_queued: bool = False,
) -> _PreparedArtifact:
    if (reserved_artifact_id is None) != (expected_reservation_key_id is None):
        raise ValueError(
            "HLS reservation artifact ID and attempt key must be supplied together"
        )
    with transaction.atomic():
        video = VideoFile.objects.select_for_update().get(pk=video_id)
        artifacts = video.hls_artifacts.select_for_update().filter(
            artifact_kind=artifact_kind.value,
        )
        ready = artifacts.filter(status=VideoHlsArtifact.Status.READY.value).first()
        artifact: VideoHlsArtifact | None = None
        if reserved_artifact_id is not None:
            artifact = artifacts.filter(pk=reserved_artifact_id).first()
            prepared = _prepare_reserved_artifact(
                artifact,
                expected_key_id=expected_reservation_key_id,
                source_file_name=source_file_name,
                source_generation_id=source_generation_id,
                source_content_hash=source_content_hash,
                requested_encoding_profile_name=requested_encoding_profile_name,
                video_id=video_id,
                artifact_kind=artifact_kind,
            )
            if prepared is not None:
                return prepared
        if reserved_artifact_id is None and not force:
            cached = _reusable_hls_artifact(
                artifacts,
                ready,
                source_file_name=source_file_name,
                source_generation_id=source_generation_id,
                source_content_hash=source_content_hash,
                requested_encoding_profile_name=requested_encoding_profile_name,
            )
            if cached is not None:
                return _PreparedArtifact.from_artifact(cached)
        if artifact is None:
            artifact = artifacts.filter(status__in=HLS_IN_FLIGHT_STATUSES).first()
        if artifact is not None and reserved_artifact_id is None:
            recovered = _recover_stale_in_flight_artifact(
                artifact,
                video_id=video_id,
                artifact_kind=artifact_kind,
            )
            if recovered:
                artifact = None
        if artifact is not None:
            if (
                artifact.status == VideoHlsArtifact.Status.QUEUED.value
                and reserved_artifact_id is None
                and not claim_queued
            ):
                return _PreparedArtifact.from_artifact(artifact)
            # A reserved attempt reaching this point is queued or a stale
            # materialization of the same fenced attempt, so it is reclaimed.
            if reserved_artifact_id is None and artifact.status in {
                VideoHlsArtifact.Status.MATERIALIZING.value,
                VideoHlsArtifact.Status.VALIDATED.value,
            }:
                return _PreparedArtifact.from_artifact(artifact)

        if artifact is None:
            artifact = VideoHlsArtifact(
                video=video,
                artifact_kind=artifact_kind.value,
                encoding_profile_name=requested_encoding_profile_name,
            )
        selected_encoding_profile_name = str(artifact.encoding_profile_name)
        hls_encoding_profile_by_name(selected_encoding_profile_name)
        set_hls_artifact_status(artifact, VideoHlsArtifact.Status.MATERIALIZING)
        if reserved_artifact_id is None:
            artifact.key_id = key_id
        artifact.source_generation_id = source_generation_id
        artifact.encoding_profile_name = selected_encoding_profile_name
        artifact.key_ciphertext = key_ciphertext
        artifact.key_nonce = key_nonce
        artifact.key_wrap_algorithm = HLS_KEY_WRAP_ALGORITHM
        artifact.iv_hex = iv_hex
        artifact.playlist_relative_path = ""
        artifact.segment_directory_relative_path = ""
        artifact.segment_count = 0
        artifact.source_file_name = source_file_name
        artifact.source_content_hash = source_content_hash
        artifact.last_error = ""
        artifact.error_code = VideoHlsArtifact.ErrorCode.NONE.value
        artifact.full_clean()
        artifact.save()
        return _PreparedArtifact.from_artifact(artifact, should_materialize=True)


def _mark_artifact_validated(
    *,
    artifact_id: int,
    expected_key_id: UUID,
    segment_count: int,
) -> VideoHlsArtifact:
    with transaction.atomic():
        artifact = VideoHlsArtifact.objects.select_for_update().get(pk=artifact_id)
        if (
            artifact.status != VideoHlsArtifact.Status.MATERIALIZING.value
            or artifact.key_id != expected_key_id
        ):
            raise RuntimeError(
                "HLS materialization ownership was lost before READY publication: "
                f"artifact={artifact_id} expected_key={expected_key_id} "
                f"current_key={artifact.key_id} current_status={artifact.status}"
            )
        set_hls_artifact_status(artifact, VideoHlsArtifact.Status.VALIDATED)
        artifact.segment_count = segment_count
        artifact.last_error = ""
        artifact.error_code = VideoHlsArtifact.ErrorCode.NONE.value
        artifact.full_clean()
        artifact.save(
            update_fields=[
                "status",
                "segment_count",
                "last_error",
                "error_code",
                "updated_at",
            ]
        )
        return artifact


def _publish_validated_artifact(
    *,
    video_id: int,
    artifact_kind: VideoArtifactKind,
    artifact_id: int,
    expected_key_id: UUID,
    temp_output_dir: Path,
    target_dir: Path,
) -> VideoHlsArtifact:
    from endoreg_db.services.media.operation_gate import (
        video_has_active_media_operation_leases,
    )

    with transaction.atomic():
        video = VideoFile.objects.select_for_update().get(pk=int(video_id))
        artifacts = video.hls_artifacts.select_for_update().filter(
            artifact_kind=artifact_kind.value,
        )
        artifact = artifacts.get(pk=artifact_id)
        ready = artifacts.filter(status=VideoHlsArtifact.Status.READY.value).first()
        action = derive_hls_publication_action(
            attempt_status=str(artifact.status),
            owner_matches=artifact.key_id == expected_key_id,
            has_active_lease=video_has_active_media_operation_leases(int(video.pk)),
            has_ready_generation=ready is not None,
        )
        match action:
            case HlsPublicationAction.DEFER:
                raise MediaOperationDeferred(
                    "HLS publication deferred because media operation leases are active."
                )
            case HlsPublicationAction.REJECT:
                raise RuntimeError(
                    "HLS materialization ownership was lost before READY publication: "
                    f"artifact={artifact_id} expected_key={expected_key_id} "
                    f"current_key={artifact.key_id} current_status={artifact.status}"
                )
            case HlsPublicationAction.REPLACE_READY:
                superseded = ready
            case HlsPublicationAction.PUBLISH_INITIAL:
                superseded = None

        playlist_path = target_dir / "playlist.m3u8"
        if temp_output_dir.is_dir():
            _commit_hls_output(
                temp_output_dir=temp_output_dir,
                target_dir=target_dir,
            )
        segment_count = _assert_hls_outputs(
            playlist_path=playlist_path,
            target_dir=target_dir,
        )
        if segment_count != int(artifact.segment_count):
            raise RuntimeError(
                "Validated HLS segment count changed before publication: "
                f"expected={artifact.segment_count} actual={segment_count}"
            )

        if superseded is not None and set_hls_artifact_status(
            superseded, VideoHlsArtifact.Status.SUPERSEDED
        ):
            superseded.error_code = VideoHlsArtifact.ErrorCode.NONE.value
            superseded.save(update_fields=["status", "error_code", "updated_at"])

        set_hls_artifact_status(artifact, VideoHlsArtifact.Status.READY)
        artifact.playlist_relative_path = to_protected_media_relative(playlist_path)
        artifact.segment_directory_relative_path = to_protected_media_relative(
            target_dir
        )
        artifact.segment_count = segment_count
        artifact.last_error = ""
        artifact.error_code = VideoHlsArtifact.ErrorCode.NONE.value
        artifact.full_clean()
        artifact.save(
            update_fields=[
                "status",
                "playlist_relative_path",
                "segment_directory_relative_path",
                "segment_count",
                "last_error",
                "error_code",
                "updated_at",
            ]
        )
        return artifact


def _hls_root_for_kind(artifact_kind: VideoArtifactKind) -> Path:
    root = (
        get_runtime_paths().streamable_videos_raw_media
        if artifact_kind == VideoArtifactKind.RAW
        else get_runtime_paths().streamable_videos_processed_media
    )
    return ensure_within_protected_media_root(Path(root).resolve() / "hls")


def _artifact_target_dir(
    *,
    video: VideoFile,
    artifact_kind: VideoArtifactKind,
    key_id: UUID,
) -> Path:
    return ensure_within_protected_media_root(
        _hls_root_for_kind(artifact_kind) / str(video.uuid) / str(key_id) / "v0"
    )


def _temporary_key_dir(*, video_id: int, key_id: UUID) -> Path:
    return ensure_within_runtime_root(
        get_runtime_paths().transcoding
        / "hls_key_material"
        / str(video_id)
        / str(key_id)
    )


def _temporary_output_dir(*, video_id: int, key_id: UUID) -> Path:
    return ensure_within_runtime_root(
        get_runtime_paths().transcoding / "hls_output" / str(video_id) / str(key_id)
    )


def _temporary_plaintext_source_dir(*, video_id: int, key_id: UUID) -> Path:
    return ensure_within_runtime_root(
        get_runtime_paths().transcoding
        / "hls_plaintext_source"
        / str(video_id)
        / str(key_id)
    )


def _write_transient_key_files(
    *,
    temp_dir: Path,
    cek: bytes,
    key_uri: str,
    iv_hex: str,
) -> tuple[Path, Path]:
    ensure_directory(temp_dir, dir_mode=HLS_TEMP_DIRECTORY_MODE)
    key_path = temp_dir / "hls.key"
    key_info_path = temp_dir / "key_info.txt"
    atomic_write_file(
        destination=key_path,
        content=(cek,),
        required_bytes=len(cek),
        file_mode=HLS_TEMP_FILE_MODE,
        dir_mode=HLS_TEMP_DIRECTORY_MODE,
    )
    key_info_payload = f"{key_uri}\n{key_path}\n{iv_hex}\n".encode()
    atomic_write_file(
        destination=key_info_path,
        content=(key_info_payload,),
        required_bytes=len(key_info_payload),
        file_mode=HLS_TEMP_FILE_MODE,
        dir_mode=HLS_TEMP_DIRECTORY_MODE,
    )
    return key_path, key_info_path


@contextmanager
def _temporary_hls_key_material(
    *,
    temp_key_dir: Path,
    cek: bytes,
    key_uri: str,
    iv_hex: str,
) -> Generator[tuple[Path, Path], None, None]:
    ensure_directory(temp_key_dir, dir_mode=HLS_TEMP_DIRECTORY_MODE)
    key_path = temp_key_dir / "hls.key"
    key_info_path = temp_key_dir / "key_info.txt"
    try:
        _write_transient_key_files(
            temp_dir=temp_key_dir, cek=cek, key_uri=key_uri, iv_hex=iv_hex
        )
        yield key_path, key_info_path
    finally:
        safe_unlink_file(key_path, missing_ok=True)
        safe_unlink_file(key_info_path, missing_ok=True)
        safe_rmtree(temp_key_dir, missing_ok=True)


def _stderr_tail(chunks: deque[bytes]) -> str:
    return b"".join(chunks).decode("utf-8", errors="replace").strip()


def _drain_pipe_tail(pipe: BinaryIO, chunks: deque[bytes]) -> None:
    total_bytes = 0
    for chunk in iter(lambda: pipe.read(8192), b""):
        chunks.append(chunk)
        total_bytes += len(chunk)
        while total_bytes > FFMPEG_STDERR_TAIL_BYTES and chunks:
            total_bytes -= len(chunks.popleft())


def _source_size_bytes(field_file: FieldFile) -> int | None:
    try:
        value = int(getattr(field_file, "size"))
    except (AttributeError, TypeError, ValueError, OSError):
        return None
    return value if value > 0 else None


def _materialize_seekable_plaintext_source(
    *,
    source: BinaryIO,
    source_file_name: str,
    source_size_bytes: int | None,
    temp_source_dir: Path,
) -> Path:
    ensure_directory(temp_source_dir, dir_mode=HLS_TEMP_DIRECTORY_MODE)
    suffix = Path(source_file_name).suffix.lower() or ".mp4"
    destination = temp_source_dir / f"source{suffix}"
    atomic_write_file(
        destination=destination,
        content=iter(partial(source.read, HLS_SOURCE_CHUNK_BYTES), b""),
        required_bytes=source_size_bytes,
        file_mode=HLS_TEMP_FILE_MODE,
        dir_mode=HLS_TEMP_DIRECTORY_MODE,
    )
    return destination


def _cleanup_seekable_plaintext_source(
    *,
    temp_source_dir: Path,
    source_path: Path | None,
) -> None:
    if source_path is not None:
        safe_unlink_file(source_path, missing_ok=True)
    safe_rmtree(temp_source_dir, missing_ok=True)


def _hls_output_progress(
    *,
    segment_dir: Path,
    playlist_path: Path,
) -> _HlsOutputProgress:
    return _HlsOutputProgress(
        *native.scan_hls_output_progress(segment_dir, playlist_path)
    )


def _wait_for_ffmpeg_completion(
    *,
    process: subprocess.Popen[bytes],
    segment_pattern: Path,
    playlist_path: Path,
) -> int:
    started_at = time.monotonic()
    total_timeout_seconds = float(get_ffmpeg_transcode_timeout_seconds())
    last_progress_at = started_at
    last_progress = _hls_output_progress(
        segment_dir=segment_pattern.parent,
        playlist_path=playlist_path,
    )

    while True:
        try:
            return process.wait(timeout=FFMPEG_PROCESS_POLL_INTERVAL_SECONDS)
        except subprocess.TimeoutExpired:
            pass

        now = time.monotonic()
        if now - started_at > total_timeout_seconds:
            raise TimeoutError(
                "FFmpeg exceeded total HLS transcode timeout "
                f"after {total_timeout_seconds:.1f}s"
            )

        current_progress = _hls_output_progress(
            segment_dir=segment_pattern.parent,
            playlist_path=playlist_path,
        )
        if current_progress != last_progress:
            last_progress = current_progress
            last_progress_at = now
            continue

        idle_seconds = now - last_progress_at
        if idle_seconds > FFMPEG_OUTPUT_PROGRESS_WATCHDOG_SECONDS:
            raise TimeoutError(
                "FFmpeg HLS output stalled for "
                f"{idle_seconds:.1f}s while waiting for completion"
            )


def get_ffmpeg_thread_count() -> int:
    """
    Determines safe thread allocation for HLS encoding.
    Prioritizes explicit env override, falls back to (CPUs - 2).
    """
    configured_threads = os.environ.get(HLS_FFMPEG_THREADS_ENV)
    if configured_threads is not None:
        try:
            parsed_threads = int(configured_threads)
        except ValueError as exc:
            raise RuntimeError(
                f"{HLS_FFMPEG_THREADS_ENV} must be a positive integer"
            ) from exc
        if parsed_threads < 1:
            raise RuntimeError(f"{HLS_FFMPEG_THREADS_ENV} must be a positive integer")
        return parsed_threads

    cpu_count = os.cpu_count()
    if cpu_count is None:
        return 1
    return max(1, cpu_count - 2)


def _ffmpeg_command(
    *,
    key_info_path: Path,
    segment_pattern: Path,
    playlist_path: Path,
    segment_base_url: str,
    encoding_profile: HlsEncodingProfile,
    input_arg: str = "pipe:0",
) -> list[str]:
    ffmpeg_executable = ffmpeg_wrapper.resolve_ffmpeg_executable()
    threads = get_ffmpeg_thread_count()
    storage_profile = configured_video_storage_profile()

    if ffmpeg_executable is None:
        raise RuntimeError("ffmpeg executable is not available")
    return native.hls_ffmpeg_command(
        ffmpeg_executable,
        input_arg,
        encoding_profile.ffmpeg_encoder_args(cpu_threads=threads),
        (
            HLS_VIDEO_PROFILE,
            str(storage_profile.max_bit_rate_bps),
            str(storage_profile.max_bit_rate_bps * 2),
        ),
        (
            HLS_VIDEO_PIXEL_FORMAT,
            STANDARD_VIDEO_ENCODING.filter_chain(),
            HLS_VIDEO_COLOR_RANGE,
        ),
        (
            str(key_info_path),
            segment_base_url,
            str(segment_pattern),
            str(playlist_path),
        ),
    )


def _local_hls_validation_playlist(
    *,
    playlist_path: Path,
    key_info_path: Path,
) -> Path:
    key_info_lines = key_info_path.read_text(encoding="utf-8").splitlines()
    if len(key_info_lines) != 3:
        raise RuntimeError("HLS key info must contain URI, key path, and IV")
    key_path = ensure_within_runtime_root(Path(key_info_lines[1]))
    if not key_path.is_file() or key_path.stat().st_size != HLS_CONTENT_KEY_BYTES:
        raise RuntimeError("HLS profile validation key is missing or invalid")
    validation_key_path = playlist_path.with_name(".profile-validation.key")
    key_payload = key_path.read_bytes()
    atomic_write_file(
        destination=validation_key_path,
        content=(key_payload,),
        required_bytes=len(key_payload),
        file_mode=HLS_TEMP_FILE_MODE,
        dir_mode=HLS_TEMP_DIRECTORY_MODE,
    )

    rewritten_lines, segment_indices, error = native.hls_validation_playlist_plan(
        playlist_path.read_text(encoding="utf-8")
    )
    for line_index in segment_indices:
        segment_name = Path(urlsplit(rewritten_lines[line_index]).path).name
        segment_path = ensure_within_runtime_root(playlist_path.parent / segment_name)
        if not segment_path.is_file() or segment_path.stat().st_size <= 0:
            raise RuntimeError(
                f"HLS profile validation segment is missing: {segment_name}"
            )
        rewritten_lines[line_index] = segment_path.name

    if error is not None:
        raise RuntimeError(error)
    payload = ("\n".join(rewritten_lines) + "\n").encode("utf-8")
    validation_path = playlist_path.with_name(".profile-validation.m3u8")
    atomic_write_file(
        destination=validation_path,
        content=(payload,),
        required_bytes=len(payload),
        file_mode=HLS_TEMP_FILE_MODE,
        dir_mode=HLS_TEMP_DIRECTORY_MODE,
    )
    return validation_path


def _validate_generated_hls_profile(
    *,
    playlist_path: Path,
    key_info_path: Path,
    source_probe: VideoArtifactProbe,
    source_frame_timestamps: list[FramePresentationTimestamp],
    encoder_stats_path: Path,
    source_content_hash: str,
) -> None:
    validation_path = _local_hls_validation_playlist(
        playlist_path=playlist_path,
        key_info_path=key_info_path,
    )
    try:
        output_probe = probe_video_artifact(
            validation_path,
            input_policy=FFprobeInputPolicy.TRUSTED_LOCAL_HLS,
        )
        output_frame_timestamps = probe_video_frame_timestamps(
            validation_path, require_original_pts=True
        )
        if (
            source_probe.timeline.time_base_num is None
            or source_probe.timeline.time_base_den is None
            or output_probe.timeline.time_base_num is None
            or output_probe.timeline.time_base_den is None
        ):
            raise ValueError(
                "HLS provenance requires exact source and output time bases"
            )
        source_coordinates = VideoFrameTimeline(
            content_hash=source_content_hash,
            time_base_num=source_probe.timeline.time_base_num,
            time_base_den=source_probe.timeline.time_base_den,
            presentation_timestamps=[
                frame.presentation_timestamp for frame in source_frame_timestamps
            ],
        )
        output_coordinates = VideoFrameTimeline(
            content_hash=get_file_hash(playlist_path),
            time_base_num=output_probe.timeline.time_base_num,
            time_base_den=output_probe.timeline.time_base_den,
            presentation_timestamps=[
                frame.presentation_timestamp for frame in output_frame_timestamps
            ],
        )
        persist_frame_provenance(
            read_encoder_provenance(
                encoder_stats_path,
                source=source_coordinates,
                output=output_coordinates,
                allow_container_offset=True,
                allow_decoder_offset=True,
            )
        )
        logger.info(
            "Validated HLS frame presentation timestamp provenance before publication: "
            "playlist=%s frames=%s",
            playlist_path,
            len(output_frame_timestamps),
        )
    finally:
        safe_unlink_file(validation_path, missing_ok=True)
        safe_unlink_file(
            playlist_path.with_name(".profile-validation.key"),
            missing_ok=True,
        )


def _run_ffmpeg_hls(
    *,
    source: BinaryIO,
    source_file_name: str,
    source_size_bytes: int | None,
    temp_source_dir: Path,
    key_info_path: Path,
    segment_pattern: Path,
    playlist_path: Path,
    segment_base_url: str,
    encoding_profile: HlsEncodingProfile,
) -> None:
    with _timed_hls_phase(WorkloadPhase.ENCODER_PREFLIGHT):
        ffmpeg_executable = ffmpeg_wrapper.resolve_ffmpeg_executable()
        if ffmpeg_executable is None:
            raise RuntimeError("ffmpeg executable is not available")
        assert_hls_encoder_runtime_available(
            ffmpeg_executable=ffmpeg_executable,
            profile=encoding_profile,
        )

    source_path: Path | None = None
    source_frame_timestamps: list[FramePresentationTimestamp] = []
    try:
        with _timed_hls_phase(WorkloadPhase.SOURCE_MATERIALIZATION):
            source_path = _materialize_seekable_plaintext_source(
                source=source,
                source_file_name=source_file_name,
                source_size_bytes=source_size_bytes,
                temp_source_dir=temp_source_dir,
            )
        with _timed_hls_phase(WorkloadPhase.SOURCE_VALIDATION):
            source_probe = probe_video_artifact(source_path)
            assert_normalization_source_supported(
                source=source_probe, profile=configured_video_storage_profile()
            )
            source_content_hash = get_file_hash(source_path)
            input_arg = str(source_path)
            source_frame_timestamps = probe_video_frame_timestamps(
                source_path, require_original_pts=True
            )
    except BaseException:
        _cleanup_seekable_plaintext_source(
            temp_source_dir=temp_source_dir,
            source_path=source_path,
        )
        raise

    command = _ffmpeg_command(
        input_arg=input_arg,
        key_info_path=key_info_path,
        segment_pattern=segment_pattern,
        playlist_path=playlist_path,
        segment_base_url=segment_base_url,
        encoding_profile=encoding_profile,
    )
    encoder_stats_path = temp_source_dir / "encoder-provenance.txt"
    stats_created = False
    stderr_chunks: deque[bytes] = deque()
    try:
        atomic_create_file(destination=encoder_stats_path, content=(), file_mode=0o600)
        stats_created = True
        command[-1:-1] = encoder_provenance_args(encoder_stats_path)
        with _timed_hls_phase(WorkloadPhase.ENCODE):
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            stderr_thread: threading.Thread | None = None
            if process.stderr is not None:
                stderr_thread = threading.Thread(
                    target=_drain_pipe_tail,
                    args=(process.stderr, stderr_chunks),
                    daemon=True,
                )
                stderr_thread.start()

            try:
                return_code = _wait_for_ffmpeg_completion(
                    process=process,
                    segment_pattern=segment_pattern,
                    playlist_path=playlist_path,
                )
            except TimeoutError as exc:
                try:
                    process.kill()
                finally:
                    try:
                        return_code = process.wait(timeout=5.0)
                    except Exception:
                        return_code = -1
                raise RuntimeError(
                    "FFmpeg HLS pipeline timed out: "
                    f"returncode={return_code} stderr={_stderr_tail(stderr_chunks)}"
                ) from exc
            except (BrokenPipeError, OSError) as exc:
                try:
                    process.kill()
                finally:
                    try:
                        return_code = process.wait(timeout=5.0)
                    except Exception:
                        return_code = -1
                raise RuntimeError(
                    "FFmpeg HLS pipeline terminated while reading source: "
                    f"returncode={return_code} stderr={_stderr_tail(stderr_chunks)}"
                ) from exc
            except RuntimeError as exc:
                try:
                    process.kill()
                finally:
                    try:
                        return_code = process.wait(timeout=5.0)
                    except Exception:
                        return_code = -1
                raise RuntimeError(
                    "FFmpeg HLS stdin pipeline failed: "
                    f"returncode={return_code} stderr={_stderr_tail(stderr_chunks)}"
                ) from exc
            except BaseException:
                try:
                    process.kill()
                finally:
                    try:
                        process.wait(timeout=5.0)
                    except subprocess.TimeoutExpired:
                        logger.warning(
                            "HLS transcoder did not exit within 5 s after kill",
                            extra={"pid": process.pid},
                        )
                raise
            finally:
                if stderr_thread is not None:
                    stderr_thread.join(timeout=5.0)

            if return_code != 0:
                raise RuntimeError(
                    "FFmpeg HLS pipeline failed: "
                    f"returncode={return_code} stderr={_stderr_tail(stderr_chunks)}"
                )
        if get_file_hash(source_path) != source_content_hash:
            raise ValueError("HLS source changed during provenance capture")
        with _timed_hls_phase(WorkloadPhase.OUTPUT_VALIDATION):
            _validate_generated_hls_profile(
                playlist_path=playlist_path,
                key_info_path=key_info_path,
                source_probe=source_probe,
                source_frame_timestamps=source_frame_timestamps,
                encoder_stats_path=encoder_stats_path,
                source_content_hash=source_content_hash,
            )
    finally:
        if stats_created:
            safe_unlink_file(encoder_stats_path, missing_ok=True)
        _cleanup_seekable_plaintext_source(
            temp_source_dir=temp_source_dir,
            source_path=source_path,
        )


def _open_field_file(field_file: FieldFile) -> BinaryIO:
    field_file.open("rb")
    return cast(BinaryIO, field_file.file)


@contextmanager
def _open_hls_source(source: _HlsSource) -> Generator[BinaryIO, None, None]:
    field_file = source.field_file
    handle = _open_field_file(field_file)
    try:
        yield handle
    finally:
        field_file.close()


def _ready_artifact_paths_exist(artifact: VideoHlsArtifact) -> bool:
    playlist_path = resolve_existing_protected_media_path(
        artifact.playlist_relative_path
    )
    segment_dir = resolve_existing_protected_media_path(
        artifact.segment_directory_relative_path
    )
    if playlist_path is None or segment_dir is None:
        return False
    if not playlist_path.is_file() or not segment_dir.is_dir():
        return False
    if int(artifact.segment_count) <= 0:
        return False
    try:
        playlist_text = playlist_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    lines = playlist_text.splitlines()
    if not lines or lines[0] != "#EXTM3U" or lines[-1] != "#EXT-X-ENDLIST":
        return False
    key_path = build_video_hls_key_path(artifact.video_id, str(artifact.key_id))
    keys = [line for line in lines if line.startswith("#EXT-X-KEY:")]
    if len(keys) != 1 or not keys[0].startswith(
        f'#EXT-X-KEY:METHOD=AES-128,URI="{key_path}"'
    ):
        return False
    base = build_video_hls_segment_base_path(artifact.video_id, str(artifact.key_id))
    references = native.hls_playlist_segment_references(playlist_text)
    if len(references) != int(artifact.segment_count):
        return False
    for reference in references:
        name = reference.removeprefix(base)
        if not reference.startswith(base) or not native.is_hls_segment_name(
            name, allow_backslash=False
        ):
            return False
        path = segment_dir / name
        try:
            if not path.is_file() or path.stat().st_size == 0:
                return False
        except FileNotFoundError:
            return False
    return True


def _result_from_ready_artifact(
    artifact: VideoHlsArtifact,
    *,
    status: str,
    detail: str = "",
) -> HlsMaterializationResult:
    return HlsMaterializationResult(
        video_id=int(artifact.video_id),
        artifact_kind=cast(HlsArtifactKind, str(artifact.artifact_kind)),
        status=status,
        key_id=str(artifact.key_id),
        playlist_relative_path=str(artifact.playlist_relative_path),
        segment_directory_relative_path=str(artifact.segment_directory_relative_path),
        segment_count=int(artifact.segment_count),
        detail=detail,
    )


def _existing_ready_result(
    *,
    video_id: int,
    artifact_kind: VideoArtifactKind,
) -> HlsMaterializationResult | None:
    artifact = (
        VideoHlsArtifact.objects.filter(
            video_id=video_id,
            artifact_kind=artifact_kind.value,
            status=VideoHlsArtifact.Status.READY.value,
        )
        .select_related("video")
        .first()
    )
    if artifact is None:
        return None

    resolve_hls_timeline_validation(artifact.video, artifact_kind)
    if not _ready_artifact_matches_current_source(
        video=artifact.video, artifact=artifact
    ):
        return None
    if not _ready_artifact_paths_exist(artifact):
        _mark_artifact_failed(
            artifact_id=int(artifact.pk),
            expected_key_id=artifact.key_id,
            expected_status=VideoHlsArtifact.Status.READY.value,
            error_code=VideoHlsArtifact.ErrorCode.INCONSISTENT_ARTIFACT.value,
        )
        return None
    return _result_from_ready_artifact(artifact, status="already_ready")


def _assert_hls_outputs(
    *,
    playlist_path: Path,
    target_dir: Path,
) -> int:
    if not playlist_path.is_file() or playlist_path.stat().st_size <= 0:
        raise RuntimeError("FFmpeg did not produce a non-empty HLS playlist")
    segments = sorted(target_dir.glob("seg_*.ts"))
    if not segments:
        raise RuntimeError("FFmpeg did not produce HLS segments")
    for segment in segments:
        if not segment.is_file() or segment.stat().st_size <= 0:
            raise RuntimeError(f"FFmpeg produced an invalid HLS segment: {segment}")
        set_path_mode(segment, HLS_FILE_MODE)
    set_path_mode(playlist_path, HLS_FILE_MODE)
    return len(segments)


def _commit_hls_output(
    *,
    temp_output_dir: Path,
    target_dir: Path,
) -> None:
    if not temp_output_dir.is_dir():
        raise RuntimeError("FFmpeg HLS temporary output directory is missing")
    safe_rmtree(target_dir, missing_ok=True)
    ensure_directory(target_dir.parent, dir_mode=HLS_DIRECTORY_MODE)
    atomic_move_path(
        source=temp_output_dir,
        destination=target_dir,
        dir_mode=HLS_DIRECTORY_MODE,
    )
    set_path_mode(target_dir, HLS_DIRECTORY_MODE)


def _iter_path_tree(path: Path) -> Iterable[Path]:
    if not path.exists():
        return ()
    return tuple(path.rglob("*"))


def _cleanup_partial_output(target_dir: Path) -> None:
    safe_rmtree(target_dir, missing_ok=True)
    parent = target_dir.parent
    if parent.exists() and not any(_iter_path_tree(parent)):
        safe_rmtree(parent, missing_ok=True)


def _cleanup_replaced_artifact(snapshot: _ArtifactSnapshot | None) -> None:
    if snapshot is None:
        return

    artifact = (
        VideoHlsArtifact.objects.select_related("video")
        .filter(
            pk=snapshot.artifact_id,
            key_id=snapshot.key_id,
            status=VideoHlsArtifact.Status.SUPERSEDED.value,
        )
        .first()
    )
    if artifact is None:
        return
    # A processed master replacement owns retirement of its old HLS. Keep it
    # recoverable until the import success transaction commits and leases expire.
    if artifact.artifact_kind == "processed" and any(
        item.source_name == snapshot.source_file_name
        for item in cleanup_receipts(artifact.video.meta)
    ):
        return

    # Missing files are an idempotent retry; an unsafe persisted path is not.
    resolve_protected_media_path(snapshot.playlist_relative_path)
    resolve_protected_media_path(snapshot.segment_directory_relative_path)
    playlist_path = resolve_existing_protected_media_path(
        snapshot.playlist_relative_path
    )
    segment_dir = resolve_existing_protected_media_path(
        snapshot.segment_directory_relative_path
    )
    if segment_dir is not None:
        safe_rmtree(segment_dir, missing_ok=True)
        parent = segment_dir.parent
        if parent.exists() and not any(_iter_path_tree(parent)):
            safe_rmtree(parent, missing_ok=True)
    elif playlist_path is not None:
        safe_unlink_file(playlist_path, missing_ok=True)
    VideoHlsArtifact.objects.filter(
        pk=snapshot.artifact_id,
        key_id=snapshot.key_id,
        status=VideoHlsArtifact.Status.SUPERSEDED.value,
    ).delete()


def _retry_failed_hls_cleanup(
    *, video_id: int, artifact_kind: VideoArtifactKind
) -> None:
    from endoreg_db.services.media.operation_gate import (
        video_has_active_media_operation_leases,
    )

    with transaction.atomic():
        video = VideoFile.objects.select_for_update().get(pk=video_id)
        failed = VideoHlsArtifact.objects.filter(
            video_id=video_id,
            artifact_kind=artifact_kind.value,
            status=VideoHlsArtifact.Status.FAILED.value,
        ).order_by("pk")
        if not failed.exists():
            return
        if video_has_active_media_operation_leases(video_id):
            raise MediaOperationDeferred(
                "HLS staging cleanup deferred by active media leases."
            )
        # Retain failure diagnostics; only directories owned by these terminal
        # attempt keys are eligible. Stream records in bounded memory.
        for artifact in failed.iterator(chunk_size=100):
            cleanup_transient_hls_artifact(video_id=video_id, key_id=artifact.key_id)
            _cleanup_partial_output(
                _artifact_target_dir(
                    video=video, artifact_kind=artifact_kind, key_id=artifact.key_id
                )
            )


def _retry_superseded_hls_cleanup(
    *, video_id: int, artifact_kind: VideoArtifactKind
) -> None:
    """Retire persisted cache generations before allocating another attempt."""
    from endoreg_db.services.media.operation_gate import (
        video_has_active_media_operation_leases,
    )

    with transaction.atomic():
        VideoFile.objects.select_for_update().get(pk=video_id)
        superseded = VideoHlsArtifact.objects.filter(
            video_id=video_id,
            artifact_kind=artifact_kind.value,
            status=VideoHlsArtifact.Status.SUPERSEDED.value,
        ).order_by("pk")
        if not superseded.exists():
            return
        if video_has_active_media_operation_leases(video_id):
            raise MediaOperationDeferred("HLS cleanup deferred by active media leases.")
        if not VideoHlsArtifact.objects.filter(
            video_id=video_id,
            artifact_kind=artifact_kind.value,
            status=VideoHlsArtifact.Status.READY.value,
        ).exists():
            raise RuntimeError("HLS cleanup requires a published replacement.")
        snapshots = [_artifact_snapshot(artifact) for artifact in superseded[:100]]
        for snapshot in snapshots:
            _cleanup_replaced_artifact(snapshot)
        backlog_remaining = superseded.count() > 100
    if backlog_remaining:
        raise RuntimeError("HLS cleanup backlog requires another bounded retry.")


def cleanup_transient_hls_artifact(*, video_id: int, key_id: UUID) -> None:
    temp_key_dir = _temporary_key_dir(video_id=video_id, key_id=key_id)
    safe_unlink_file(temp_key_dir / "key_info.txt", missing_ok=True)
    safe_unlink_file(temp_key_dir / "hls.key", missing_ok=True)
    safe_rmtree(temp_key_dir, missing_ok=True)

    temp_source_dir = _temporary_plaintext_source_dir(
        video_id=video_id,
        key_id=key_id,
    )
    if temp_source_dir.exists():
        for source_path in temp_source_dir.rglob("*"):
            if source_path.is_file():
                safe_unlink_file(source_path, missing_ok=True)
    safe_rmtree(temp_source_dir, missing_ok=True)

    safe_rmtree(
        _temporary_output_dir(video_id=video_id, key_id=key_id),
        missing_ok=True,
    )


@transaction.atomic
def delete_video_hls_artifacts(
    video: VideoFile,
    *,
    artifact_kind: object,
) -> bool:
    """Delete one video's HLS state and all owned files for an artifact kind."""
    video_pk = getattr(video, "pk", None)
    if not isinstance(video_pk, int):
        raise ValueError("Cannot delete HLS artifacts for an unsaved video.")
    from endoreg_db.services.media.operation_gate import defer_if_video_media_busy

    parsed_kind = coerce_hls_artifact_kind(artifact_kind)
    locked_video = VideoFile.objects.select_for_update().get(pk=video_pk)
    defer_if_video_media_busy(video_id=video_pk)
    artifacts = tuple(
        locked_video.hls_artifacts.select_for_update().filter(
            artifact_kind=parsed_kind.value,
        )
    )

    video_hls_dir = ensure_within_protected_media_root(
        _hls_root_for_kind(parsed_kind) / str(locked_video.uuid)
    )
    removed = video_hls_dir.exists() or bool(artifacts)
    safe_rmtree(video_hls_dir, missing_ok=True)

    for artifact in artifacts:
        transient_paths = (
            _temporary_key_dir(video_id=int(locked_video.pk), key_id=artifact.key_id),
            _temporary_plaintext_source_dir(
                video_id=int(locked_video.pk),
                key_id=artifact.key_id,
            ),
            _temporary_output_dir(
                video_id=int(locked_video.pk),
                key_id=artifact.key_id,
            ),
        )
        removed = removed or any(path.exists() for path in transient_paths)
        cleanup_transient_hls_artifact(
            video_id=int(locked_video.pk),
            key_id=artifact.key_id,
        )

    if artifacts:
        VideoHlsArtifact.objects.filter(
            pk__in=[int(artifact.pk) for artifact in artifacts]
        ).delete()

    logger.info(
        "Deleted %s HLS artifacts for video=%s artifact_records=%s removed=%s",
        parsed_kind.value,
        locked_video.pk,
        len(artifacts),
        removed,
    )
    return removed


def _existing_attempt_result(prepared: _PreparedArtifact) -> HlsMaterializationResult:
    artifact = VideoHlsArtifact.objects.get(pk=prepared.artifact_id)
    status = native.existing_hls_attempt(artifact.status, artifact.error_code or "")
    if status == "already_ready":
        return _result_from_ready_artifact(artifact, status="already_ready")
    if status == "failed_validation":
        return HlsMaterializationResult(
            video_id=int(artifact.video_id),
            artifact_kind=cast(HlsArtifactKind, str(artifact.artifact_kind)),
            status="failed_validation",
            key_id=str(artifact.key_id),
            playlist_relative_path="",
            segment_directory_relative_path="",
            segment_count=0,
            detail="Deterministic HLS validation previously failed.",
        )
    return HlsMaterializationResult(
        video_id=int(artifact.video_id),
        artifact_kind=cast(HlsArtifactKind, str(artifact.artifact_kind)),
        status="already_materializing",
        key_id=str(artifact.key_id),
        playlist_relative_path="",
        segment_directory_relative_path="",
        segment_count=0,
        detail="An HLS materialization task is already active.",
    )


def _reservation_key(
    reserved_artifact_id: int | None, reservation_key_id: UUID | str | None
) -> UUID | None:
    if (reserved_artifact_id is None) != (reservation_key_id is None):
        raise ValueError(
            "HLS reservation artifact ID and attempt key must be supplied together"
        )
    expected_reservation_key_id = (
        UUID(str(reservation_key_id)) if reservation_key_id is not None else None
    )
    return expected_reservation_key_id


def _ready_for_request(
    video_id: int,
    parsed_kind: VideoArtifactKind,
    force: bool,
    reserved_artifact_id: int | None,
) -> HlsMaterializationResult | None:
    if not force and reserved_artifact_id is None:
        return _existing_ready_result(video_id=video_id, artifact_kind=parsed_kind)
    return None


def _materialize_video_hls_impl(
    video_id: int,
    *,
    artifact_kind: object = VideoArtifactKind.PROCESSED,
    force: bool = False,
    reserved_artifact_id: int | None = None,
    reservation_key_id: UUID | str | None = None,
    claim_queued: bool = False,
) -> HlsMaterializationResult:
    expected_reservation_key_id = _reservation_key(
        reserved_artifact_id, reservation_key_id
    )
    parsed_kind = coerce_hls_artifact_kind(artifact_kind)
    requested_encoding_profile = configured_hls_encoding_profile()
    existing = _ready_for_request(video_id, parsed_kind, force, reserved_artifact_id)
    if existing is not None:
        return existing

    if (
        reserved_artifact_id is not None
        and expected_reservation_key_id is not None
        and hls_attempt_is_settled(
            artifact_id=reserved_artifact_id, key_id=expected_reservation_key_id
        )
    ):
        raise HlsAttemptSettledError("HLS reserved attempt is no longer active")

    _retry_failed_hls_cleanup(video_id=int(video_id), artifact_kind=parsed_kind)
    _retry_superseded_hls_cleanup(video_id=int(video_id), artifact_kind=parsed_kind)

    from endoreg_db.services.media.operation_gate import defer_if_video_media_busy

    defer_if_video_media_busy(video_id=int(video_id))

    video = VideoFile.objects.get(pk=int(video_id))
    try:
        source_ref = resolve_hls_source(video, parsed_kind)
        source_content_hash = _source_content_hash(source_ref)
    except FileNotFoundError:
        # A source may disappear after dispatch. Only settle our own queued
        # reservation, never a concurrent worker or a different video/kind.
        if (
            reserved_artifact_id is not None
            and VideoHlsArtifact.objects.filter(
                pk=reserved_artifact_id,
                video_id=video.pk,
                artifact_kind=parsed_kind.value,
            ).exists()
        ):
            _mark_artifact_failed(
                artifact_id=reserved_artifact_id,
                expected_key_id=expected_reservation_key_id,
                expected_status=VideoHlsArtifact.Status.QUEUED.value,
                error_code=VideoHlsArtifact.ErrorCode.INCONSISTENT_ARTIFACT.value,
            )
        raise HlsSourceMissing("missing_source") from None
    timeline_validation = resolve_hls_timeline_validation(video, parsed_kind)
    timeline_validation = replace(
        timeline_validation,
        source_content_hash=source_content_hash,
    )
    source_file_name = source_ref.source_file_name

    if reserved_artifact_id is not None:
        reserved = VideoHlsArtifact.objects.get(pk=reserved_artifact_id)
        if not native.admit_hls_claim(
            (
                int(reserved.video_id) == int(video.pk),
                reserved.artifact_kind == parsed_kind.value,
                reserved.key_id == expected_reservation_key_id,
            ),
            (
                reserved.source_file_name == source_file_name,
                reserved.source_generation_id
                == timeline_validation.source_generation_id,
                reserved.source_content_hash == source_content_hash,
            ),
        ):
            _mark_artifact_failed(
                artifact_id=int(reserved.pk),
                expected_key_id=expected_reservation_key_id,
                expected_status=VideoHlsArtifact.Status.QUEUED.value,
                error_code=VideoHlsArtifact.ErrorCode.VALIDATION_FAILED.value,
            )
            raise VideoStorageNormalizationError(
                "HLS reserved source identity changed before claim"
            )

        # Retain the reserved contract and recheck it under the row lock.
        requested_encoding_profile = hls_encoding_profile_by_name(
            reserved.encoding_profile_name
        )

    cek = os.urandom(HLS_CONTENT_KEY_BYTES)
    key_id = expected_reservation_key_id or uuid4()
    iv_hex = os.urandom(HLS_CONTENT_KEY_BYTES).hex()
    if len(iv_hex) != HLS_IV_HEX_LENGTH:
        raise RuntimeError("Generated HLS IV has invalid length")
    key_ciphertext, key_nonce = _wrap_hls_content_key(
        cek=cek,
        video_id=int(video.pk),
        artifact_kind=parsed_kind,
        key_id=key_id,
    )
    prepared = _prepare_artifact_record(
        video_id=int(video.pk),
        artifact_kind=parsed_kind,
        source_file_name=source_file_name,
        source_generation_id=timeline_validation.source_generation_id,
        source_content_hash=source_content_hash,
        requested_encoding_profile_name=requested_encoding_profile.name.value,
        key_id=key_id,
        key_ciphertext=key_ciphertext,
        key_nonce=key_nonce,
        iv_hex=iv_hex,
        force=force,
        reserved_artifact_id=reserved_artifact_id,
        expected_reservation_key_id=expected_reservation_key_id,
        claim_queued=claim_queued,
    )

    if not prepared.should_materialize and not prepared.publish_only:
        return _existing_attempt_result(prepared)

    encoding_profile = hls_encoding_profile_by_name(prepared.encoding_profile_name)
    key_id = prepared.key_id
    target_dir = _artifact_target_dir(
        video=video,
        artifact_kind=parsed_kind,
        key_id=key_id,
    )
    temp_key_dir = _temporary_key_dir(video_id=int(video.pk), key_id=key_id)
    temp_output_dir = _temporary_output_dir(video_id=int(video.pk), key_id=key_id)
    temp_source_dir = _temporary_plaintext_source_dir(
        video_id=int(video.pk),
        key_id=key_id,
    )
    temp_playlist_path = temp_output_dir / "playlist.m3u8"
    temp_segment_pattern = temp_output_dir / "seg_%03d.ts"
    key_uri = build_video_hls_key_path(int(video.pk), str(key_id))
    segment_base_url = build_video_hls_segment_base_path(int(video.pk), str(key_id))

    preserve_validated_output = False
    published = False
    segment_count = 0
    try:
        if prepared.should_materialize:
            safe_rmtree(target_dir, missing_ok=True)
            safe_rmtree(temp_output_dir, missing_ok=True)
            ensure_directory(temp_output_dir, dir_mode=HLS_TEMP_DIRECTORY_MODE)
            with _temporary_hls_key_material(
                temp_key_dir=temp_key_dir,
                cek=cek,
                key_uri=key_uri,
                iv_hex=iv_hex,
            ) as (_, _key_info_path):
                with _open_hls_source(source_ref) as source:
                    _run_ffmpeg_hls(
                        source=source,
                        source_file_name=source_ref.source_file_name,
                        source_size_bytes=_source_size_bytes(source_ref.field_file),
                        temp_source_dir=temp_source_dir,
                        key_info_path=_key_info_path,
                        segment_pattern=temp_segment_pattern,
                        playlist_path=temp_playlist_path,
                        segment_base_url=segment_base_url,
                        encoding_profile=encoding_profile,
                    )
            segment_count = _assert_hls_outputs(
                playlist_path=temp_playlist_path,
                target_dir=temp_output_dir,
            )
        with _timed_hls_phase(WorkloadPhase.PUBLICATION):
            if prepared.should_materialize:
                _mark_artifact_validated(
                    artifact_id=prepared.artifact_id,
                    expected_key_id=prepared.key_id,
                    segment_count=segment_count,
                )
            artifact = _publish_validated_artifact(
                video_id=int(video.pk),
                artifact_kind=parsed_kind,
                artifact_id=prepared.artifact_id,
                expected_key_id=prepared.key_id,
                temp_output_dir=temp_output_dir,
                target_dir=target_dir,
            )
        published = True
        _retry_superseded_hls_cleanup(video_id=int(video.pk), artifact_kind=parsed_kind)
        return _result_from_ready_artifact(artifact, status="materialized")
    except MediaOperationDeferred:
        preserve_validated_output = True
        raise
    except BaseException as exc:
        if published:
            # Cleanup failure must not invalidate or delete the committed cache.
            raise
        if database_recovery_reason(exc) is not None:
            # A commit may have succeeded even when its acknowledgement was
            # lost. Preserve both staged and published encrypted output and the
            # fenced attempt. Redelivery checks READY/VALIDATED or waits for the
            # current MATERIALIZING lease to become stale before reclaiming.
            preserve_validated_output = True
            raise
        safe_rmtree(temp_output_dir, missing_ok=True)
        _cleanup_partial_output(target_dir)
        try:
            _mark_artifact_failed(
                artifact_id=prepared.artifact_id,
                expected_key_id=prepared.key_id,
                expected_status=None,
                error_code=(
                    VideoHlsArtifact.ErrorCode.VALIDATION_FAILED.value
                    if isinstance(exc, _HLS_VALIDATION_ERRORS)
                    else VideoHlsArtifact.ErrorCode.MATERIALIZATION_FAILED.value
                ),
            )
        except Exception:
            logger.warning(
                "HLS failure state could not be persisted: artifact=%s",
                prepared.artifact_id,
            )
        raise
    finally:
        if not preserve_validated_output:
            safe_rmtree(temp_output_dir, missing_ok=True)


def materialize_video_hls(
    video_id: int,
    *,
    artifact_kind: object = VideoArtifactKind.PROCESSED,
    force: bool = False,
    reserved_artifact_id: int | None = None,
    reservation_key_id: UUID | str | None = None,
    claim_queued: bool = False,
) -> HlsMaterializationResult:
    """Materialize HLS and emit one privacy-safe total-duration outcome."""
    started_at = start_workload_timing()
    outcome = WorkloadOutcome.FAILED
    try:
        result = _materialize_video_hls_impl(
            video_id,
            artifact_kind=artifact_kind,
            force=force,
            reserved_artifact_id=reserved_artifact_id,
            reservation_key_id=reservation_key_id,
            claim_queued=claim_queued,
        )
    except BaseException as exc:
        outcome = _hls_failure_outcome(exc)
        raise
    else:
        if hls_result_is_ready(result.status) and result.artifact_kind == "processed":
            from endoreg_db.services.video_storage.generation_cleanup import (
                cleanup_validated_raw_video,
            )

            cleanup_validated_raw_video(int(video_id), apply=True)
        if result.status == "already_ready":
            outcome = WorkloadOutcome.REUSED
        elif result.status == "already_materializing":
            outcome = WorkloadOutcome.DEFERRED
        elif result.status == "failed_validation":
            outcome = WorkloadOutcome.VALIDATION_FAILED
        else:
            outcome = WorkloadOutcome.COMPLETED
        return result
    finally:
        _emit_hls_workload_timing(
            started_at=started_at,
            phase=WorkloadPhase.TOTAL,
            outcome=outcome,
        )


def get_ready_hls_artifact(
    *,
    video: VideoFile,
    artifact_kind: object = None,
    key_id: UUID | None = None,
) -> VideoHlsArtifact:
    """Resolve a published derivative by kind, or by its exact playback key.

    Playlist admission checks every segment. Key-addressed requests validate
    the directory without rescanning siblings; segment access checks its file.
    """
    selector: dict[str, object] = {}
    if key_id is not None:
        selector["key_id"] = key_id
    if artifact_kind is not None or key_id is None:
        selector["artifact_kind"] = coerce_hls_artifact_kind(
            VideoArtifactKind.PROCESSED if artifact_kind is None else artifact_kind
        ).value
    artifact = video.hls_artifacts.get(
        status=VideoHlsArtifact.Status.READY.value, **selector
    )
    if not _ready_artifact_matches_current_source(video=video, artifact=artifact):
        raise FileNotFoundError("HLS artifact source identity is stale")
    if key_id is None:
        available = _ready_artifact_paths_exist(artifact)
    else:
        hls_playlist_path(artifact)
        segment_dir = resolve_existing_protected_media_path(
            artifact.segment_directory_relative_path
        )
        available = bool(
            segment_dir is not None
            and segment_dir.is_dir()
            and artifact.segment_count > 0
        )
    if not available:
        raise FileNotFoundError("HLS artifact files are missing")
    return artifact


def ready_hls_artifact_kind_for_key(
    *,
    video: VideoFile,
    key_id: UUID,
) -> VideoArtifactKind | None:
    """Return the kind of this video's READY derivative for a playback key.

    Unlocked read used only to authorize and prepare a request before the
    locked ``get_ready_hls_artifact`` lookup, which remains authoritative.
    """
    artifact_kind = (
        video.hls_artifacts.filter(
            key_id=key_id,
            status=VideoHlsArtifact.Status.READY.value,
        )
        .values_list("artifact_kind", flat=True)
        .first()
    )
    return None if artifact_kind is None else coerce_hls_artifact_kind(artifact_kind)


def verify_ready_hls_source_before_lock(
    *,
    video: VideoFile,
    artifact_kind: VideoArtifactKind,
) -> None:
    """Verify the READY derivative's source before the video row lock is taken.

    ``get_ready_hls_artifact`` rechecks the complete source identity under the
    video row lock. Verifying first lets that locked check reuse this process's
    digest, so concurrent playlist, key and segment requests do not wait on the
    row lock while one request decrypts and hashes the full source. Only
    sources whose digest is reusable, and READY rows the locked check would
    hash, are verified here. Failures are left to the locked check to report.
    """
    if (
        not video.hls_artifacts.filter(
            artifact_kind=artifact_kind.value,
            status=VideoHlsArtifact.Status.READY.value,
        )
        .exclude(source_content_hash="")
        .exists()
    ):
        return
    try:
        source = resolve_hls_source(video, artifact_kind)
        if not video_source_hash_is_reusable(source.field_file):
            return
        _source_content_hash(source)
    except (FileNotFoundError, ValueError, VideoStorageNormalizationError) as exc:
        logger.info(
            "Deferred HLS source verification to locked lookup: video=%s kind=%s reason=%s",
            video.pk,
            artifact_kind.value,
            type(exc).__name__,
        )


def _has_supported_encoding_profile(artifact: VideoHlsArtifact) -> bool:
    """Validate persisted provenance without applying today's encoder default."""
    return any(
        artifact.encoding_profile_name == name.value for name in HlsEncodingProfileName
    )


def hls_artifact_matches_current_source_metadata(
    *, video: VideoFile, artifact: VideoHlsArtifact
) -> bool:
    """Match published identity without decoding or hashing media in overview GETs."""
    return _artifact_matches_current_source(
        video=video, artifact=artifact, verify_content=False
    )


def _ready_artifact_matches_current_source(
    *,
    video: VideoFile,
    artifact: VideoHlsArtifact,
) -> bool:
    """Reject legacy or superseded READY rows at every playback boundary."""
    return _artifact_matches_current_source(
        video=video, artifact=artifact, verify_content=True
    )


def _artifact_matches_current_source(
    *, video: VideoFile, artifact: VideoHlsArtifact, verify_content: bool
) -> bool:
    if not artifact.source_content_hash:
        return False
    try:
        artifact_kind = coerce_hls_artifact_kind(artifact.artifact_kind)
        source = resolve_hls_source(video, artifact_kind)
        expected_hash, generation_id = _hls_source_identity(video, artifact_kind)
        if verify_content:
            expected_hash = _source_content_hash(source)
        return _matches_hls_source(
            artifact,
            source_file_name=source.source_file_name,
            source_generation_id=generation_id,
            source_content_hash=expected_hash,
        ) and _has_supported_encoding_profile(artifact)
    except (FileNotFoundError, ValueError, VideoStorageNormalizationError):
        return False


def hls_playlist_path(artifact: VideoHlsArtifact) -> Path:
    playlist_path = resolve_existing_protected_media_path(
        artifact.playlist_relative_path
    )
    if playlist_path is None or not playlist_path.is_file():
        raise FileNotFoundError("HLS playlist is not available")
    return playlist_path


def hls_segment_path(artifact: VideoHlsArtifact, segment_name: str) -> Path:
    normalized = str(segment_name).strip()
    if not native.is_hls_segment_name(normalized, allow_backslash=False):
        raise ValueError("Invalid HLS segment name")

    segment_dir = resolve_existing_protected_media_path(
        artifact.segment_directory_relative_path
    )
    if segment_dir is None or not segment_dir.is_dir():
        raise FileNotFoundError("HLS segment directory is not available")

    target = (segment_dir / normalized).resolve(strict=True)
    try:
        target.relative_to(segment_dir.resolve(strict=True))
    except ValueError as exc:
        raise ValueError("Invalid HLS segment path") from exc
    if not target.is_file():
        raise FileNotFoundError("HLS segment is not available")
    return target
