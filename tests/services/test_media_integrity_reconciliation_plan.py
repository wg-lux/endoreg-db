# pyright: reportPrivateUsage=false
from __future__ import annotations

from datetime import timedelta
import uuid
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from pytest import MonkeyPatch
from django.core.files.base import ContentFile
from django.utils import timezone
from endoreg_db.exceptions import MediaOperationDeferred
from endoreg_db.models.media.operation_lease import MediaOperationLease
from endoreg_db.utils.encryption.encrypted import EncryptedStorage
from endoreg_db.utils.paths import get_runtime_paths

import endoreg_db.services.media.integrity as media_integrity
from endoreg_db.models import (
    AIDataSet,
    AIModelTrainingRun,
    Center,
    Frame,
    LabelVideoSegment,
    UploadJob,
    VideoFile,
)
from endoreg_db.services.media.integrity import (
    MediaIntegrityOptions,
    reconcile_media_integrity,
    reconcile_upload_job_integrity,
    reconcile_video_integrity,
)
from endoreg_db.services.streaming.streamable_media import STREAMABLE_FILE_MODE
from endoreg_db.utils.file_operations import (
    atomic_write_file,
)
from endoreg_db.services.media.state import update_media_state


pytestmark = pytest.mark.django_db


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("known_hash", [False, True])
def test_upload_reconciliation_hashes_authenticated_plaintext(
    monkeypatch: MonkeyPatch, tmp_path: Path, dry_run: bool, known_hash: bool
) -> None:
    payload = b"synthetic encrypted upload"
    expected_hash = hashlib.sha256(payload).hexdigest()
    job = UploadJob.objects.create(
        content_hash=expected_hash if known_hash else "",
        source_file_persisted=True,
    )
    storage = EncryptedStorage(location=get_runtime_paths().storage)
    job.file.storage = storage
    job.file.name = storage.save(f"{uuid.uuid4().hex}.mp4", ContentFile(payload))
    job.save(update_fields=["file"])
    ciphertext_before = Path(job.file.path).read_bytes()

    repaired, lost, report = reconcile_upload_job_integrity(job, dry_run=dry_run)

    assert lost == 0
    assert repaired == (0 if known_hash else 1)
    assert report.get("action") == (None if known_hash else "set_content_hash")
    assert Path(job.file.path).read_bytes() == ciphertext_before
    job.refresh_from_db()
    assert job.status == UploadJob.Status.PENDING
    assert job.content_hash == (expected_hash if known_hash or not dry_run else "")


def test_missing_upload_source_uses_integrity_lifecycle_event(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    upload_job = cast(
        UploadJob,
        SimpleNamespace(
            pk="missing-upload-job",
            file=SimpleNamespace(name="uploads/missing.pdf"),
            source_file_persisted=True,
            content_hash="a" * 64,
        ),
    )
    transitions: list[tuple[UploadJob, str]] = []

    def record_integrity_lost(job: UploadJob, detail: str) -> None:
        transitions.append((job, detail))

    monkeypatch.setattr(
        media_integrity,
        "mark_upload_job_integrity_lost",
        record_integrity_lost,
    )

    repaired, lost, report = reconcile_upload_job_integrity(upload_job)

    assert repaired == 0
    assert lost == 1
    assert report["action"] == "lost"
    assert transitions == [(upload_job, report["detail"])]


def test_blank_persisted_upload_source_is_lost(
    monkeypatch: MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Arrange
    upload_job = cast(
        UploadJob,
        SimpleNamespace(
            pk="blank-upload-job",
            file=SimpleNamespace(name=""),
            source_file_persisted=True,
            content_hash="b" * 64,
        ),
    )
    transitions: list[str] = []

    def record_blank_source_loss(_job: UploadJob, detail: str) -> None:
        transitions.append(detail)

    monkeypatch.setattr(
        media_integrity,
        "mark_upload_job_integrity_lost",
        record_blank_source_loss,
    )

    # Act
    repaired, lost, report = reconcile_upload_job_integrity(upload_job)

    # Assert
    assert repaired == 0
    assert lost == 1
    assert report["action"] == "lost"
    assert transitions == [report["detail"]]
    assert "storage reference" in transitions[0]


def _video_with_successful_lifecycle_state() -> VideoFile:
    center = Center.objects.create(
        name=f"successful-video-center-{uuid.uuid4().hex[:8]}",
        display_name="Successful Video Center",
    )
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"successful-video-{uuid.uuid4().hex}",
        processed_file="",
    )
    state = video.get_or_create_state()
    update_media_state(
        state,
        changes={
            "sensitive_meta_processed": True,
            "anonymized": True,
            "anonymization_validated": True,
            "outside_segments_removed": True,
        },
    )
    return video


def test_successful_video_without_processed_file_is_lost() -> None:
    # Arrange
    video = _video_with_successful_lifecycle_state()

    # Act
    repaired, lost, report = reconcile_video_integrity(
        video,
        options=MediaIntegrityOptions(dry_run=True),
    )

    # Assert
    assert repaired == 0
    assert lost == 1
    assert report["status"] == "lost"


def test_processing_failure_without_integrity_evidence_is_not_lost() -> None:
    # Arrange
    center = Center.objects.create(
        name=f"failed-video-center-{uuid.uuid4().hex[:8]}",
        display_name="Failed Video Center",
    )
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"failed-video-{uuid.uuid4().hex}",
    )
    state = video.get_or_create_state()
    update_media_state(state, changes={"processing_error": True})

    # Act
    _repaired, lost, report = reconcile_video_integrity(
        video,
        options=MediaIntegrityOptions(dry_run=True),
    )

    # Assert
    assert lost == 0
    assert report.get("status") != "lost"


def test_preexisting_integrity_loss_is_counted_on_every_inventory() -> None:
    # Arrange
    video = _video_with_successful_lifecycle_state()
    video.meta = {
        "integrity_status": "lost",
        "integrity_error": "processed generation disappeared",
    }
    video.save(update_fields=["meta"])
    state = video.get_or_create_state()
    update_media_state(
        state,
        changes={
            "processing_error": True,
            "processing_started": False,
            "ready_for_export": False,
            "processed_file_sha256": "",
        },
    )

    # Act
    _repaired, lost, report = reconcile_video_integrity(
        video,
        options=MediaIntegrityOptions(dry_run=True),
    )

    # Assert
    assert lost == 1
    assert report["status"] == "lost"


def test_video_integrity_loss_propagates_to_dependent_training_ledger() -> None:
    # Arrange
    video = _video_with_successful_lifecycle_state()
    segment = LabelVideoSegment.objects.create(
        video_file=video,
        start_frame_number=0,
        end_frame_number=1,
    )
    dataset = AIDataSet.objects.create(name="integrity-dependent-training")
    dataset.video_annotations.add(segment)
    run = AIModelTrainingRun.objects.create(
        dataset=dataset,
        backbone_name="test-backbone",
        feature_mode="test-features",
        status=AIModelTrainingRun.STATUS_COMPLETED,
    )

    # Act
    media_integrity.mark_video_integrity_lost(
        video,
        "Canonical processed video is missing.",
    )

    # Assert
    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_LOST
    assert "training input video artifact was lost" in run.error


def test_integrity_loss_keeps_a_training_run_retried_after_selection(
    monkeypatch: MonkeyPatch,
) -> None:
    # Arrange
    video = _video_with_successful_lifecycle_state()
    segment = LabelVideoSegment.objects.create(
        video_file=video,
        start_frame_number=0,
        end_frame_number=1,
    )
    dataset = AIDataSet.objects.create(name="integrity-concurrent-retry")
    dataset.video_annotations.add(segment)
    run = AIModelTrainingRun.objects.create(
        dataset=dataset,
        backbone_name="test-backbone",
        feature_mode="test-features",
        status=AIModelTrainingRun.STATUS_COMPLETED,
    )
    manager = AIModelTrainingRun.objects
    original_filter = manager.filter

    def filter_after_concurrent_retry(*args: object, **kwargs: object) -> object:
        if "run_id__in" in kwargs:
            # Another worker retries the run between selection and the write.
            original_filter(run_id=run.run_id).update(
                status=AIModelTrainingRun.STATUS_RETRY_WAIT
            )
        return original_filter(*args, **kwargs)

    monkeypatch.setattr(manager, "filter", filter_after_concurrent_retry)

    # Act
    media_integrity.mark_video_integrity_lost(
        video,
        "Canonical processed video is missing.",
    )

    # Assert
    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_RETRY_WAIT
    assert "training input video artifact was lost" not in run.error


def _video_with_initialized_frames(
    tmp_path: Path,
    *,
    frame_count: int = 3,
    materialize_cache: bool = False,
) -> VideoFile:
    center = Center.objects.create(
        name=f"media-integrity-center-{uuid.uuid4().hex[:8]}",
        display_name="Media Integrity Center",
    )
    frame_dir = tmp_path / f"frames-{uuid.uuid4().hex[:8]}"
    if materialize_cache:
        frame_dir.mkdir(parents=True, exist_ok=True)

    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"media-integrity-{uuid.uuid4().hex}",
        frame_count=frame_count,
        frame_dir=str(frame_dir),
    )
    video.initialize_frames()
    Frame.objects.filter(video=video).update(is_extracted=True)

    state = video.get_or_create_state()
    update_media_state(
        state,
        changes={
            "frames_initialized": True,
            "frame_count": frame_count,
            "frames_extracted": True,
        },
    )
    return video


def _write_test_file(
    path: Path, payload: bytes, *, file_mode: int | None = None
) -> Path:
    return atomic_write_file(destination=path, content=[payload], file_mode=file_mode)


@pytest.mark.parametrize(
    ("lease_type", "minutes"),
    [
        (MediaOperationLease.LEASE_TRANSCODE, 5),
        (MediaOperationLease.LEASE_ARTIFACT_WRITE, -5),
    ],
)
def test_startup_scan_defers_busy_video_and_continues(
    tmp_path: Path, lease_type: str, minutes: int, caplog: pytest.LogCaptureFixture
) -> None:
    busy = _video_with_initialized_frames(tmp_path)
    available = _video_with_initialized_frames(tmp_path)
    original_meta = busy.meta
    lease = MediaOperationLease.objects.create(
        video=busy,
        lease_type=lease_type,
        expires_at=timezone.now() + timedelta(minutes=minutes),
    )

    summary = reconcile_media_integrity()

    assert summary.checked_videos == VideoFile.objects.count() - 1
    assert "media.integrity_deferred" in caplog.text
    busy.refresh_from_db()
    available.refresh_from_db()
    assert busy.meta == original_meta
    assert available.meta and available.meta["integrity_status"] == "ok"
    assert MediaOperationLease.objects.filter(pk=lease.pk).exists()
    with pytest.raises(MediaOperationDeferred):
        reconcile_media_integrity(video_ids=[busy.pk])


def test_reconcile_does_not_touch_frame_rows_without_frame_files(
    tmp_path: Path,
):
    video = _video_with_initialized_frames(tmp_path, frame_count=3)
    frame_dir = video.get_frame_dir_path()
    assert frame_dir is not None
    assert not frame_dir.exists()

    summary = reconcile_media_integrity(dry_run=True, video_ids=[video.pk])

    video.refresh_from_db()
    state = video.get_or_create_state()
    state.refresh_from_db()

    # Frame files are export-only; missing frame directories are never a
    # reconciliation finding and canonical frame rows stay unchanged.
    assert summary.checked_videos == 1
    assert summary.lost_records == 0
    assert "frame_cache" not in summary.as_dict()
    assert state.frames_extracted is True
    assert Frame.objects.filter(video=video, is_extracted=True).count() == 3


def test_ffmpeg_report_records_defaulted_fps_source(tmp_path: Path):
    video = _video_with_initialized_frames(tmp_path, frame_count=3)
    video.fps = None
    video.save(update_fields=["fps"])

    summary = reconcile_media_integrity(
        dry_run=True,
        video_ids=[video.pk],
        check_ffmpeg_meta=True,
    )

    report = summary.video_reports[0]["ffmpeg_metadata"]
    assert report["fps_provenance"] == "fps_defaulted"
    assert report["action"] == "fps_defaulted"
    assert report["default_fps"] == 50.0


def test_ffmpeg_report_records_db_fps_source(tmp_path: Path):
    video = _video_with_initialized_frames(tmp_path, frame_count=3)
    video.fps = 42.0
    video.save(update_fields=["fps"])

    summary = reconcile_media_integrity(
        dry_run=True,
        video_ids=[video.pk],
        check_ffmpeg_meta=True,
    )

    report = summary.video_reports[0]["ffmpeg_metadata"]
    assert report["fps_provenance"] == "fps_from_existing_db"
    assert report["existing_video_fps"] == 42.0
    assert report["action"] == "probe_unavailable"


@pytest.mark.parametrize(
    ("average_rate", "nominal_rate", "expected"),
    [
        ("٢_٤/٢", "60/2", 12.0),
        ("-125/-5", "60/2", 25.0),
        ("25/0", "60/2", 30.0),
        (f"1/{10**400}", "60/2", 30.0),
        (f"{10**400 + 1}/{10**399 + 1}", "60/2", (10**400 + 1) / (10**399 + 1)),
        ("-125/5", "invalid", None),
    ],
)
def test_ffmpeg_integrity_probe_uses_first_positive_video_rate(
    average_rate: str, nominal_rate: str, expected: float | None
) -> None:
    probe = {
        "streams": [
            {"codec_type": "audio", "avg_frame_rate": "100/1"},
            {
                "codec_type": "video",
                "avg_frame_rate": average_rate,
                "r_frame_rate": nominal_rate,
            },
        ]
    }

    assert media_integrity._probe_fps(probe) == expected


def test_ffmpeg_integrity_probe_propagates_ratio_overflow() -> None:
    with pytest.raises(OverflowError, match="integer division result too large"):
        media_integrity._probe_fps(
            {
                "streams": [
                    {
                        "codec_type": "video",
                        "avg_frame_rate": f"{10**400}/1",
                        "r_frame_rate": "50/1",
                    }
                ]
            }
        )


@pytest.mark.parametrize(
    (
        "nominal_rate",
        "stream_duration",
        "stream_bit_rate",
        "ratio",
        "duration",
        "bit_rate",
    ),
    [
        ("120/2", None, None, (120, 2), 13.5, 800_000),
        ("0/0", "", "0", (60000, 1001), None, 0),
        ("invalid", "9.5", "invalid", (None, None), 9.5, None),
    ],
)
def test_ffmpeg_metadata_persists_nominal_ratio_and_uses_format_for_missing_fields(
    nominal_rate: str,
    stream_duration: str | None,
    stream_bit_rate: str | None,
    ratio: tuple[int | None, int | None],
    duration: float | None,
    bit_rate: int | None,
) -> None:
    metadata = media_integrity._create_ffmpeg_meta_from_probe_data(
        {
            "streams": [
                {"codec_type": "audio"},
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "pix_fmt": "yuv420p",
                    "width": 640,
                    "height": 480,
                    "r_frame_rate": nominal_rate,
                    "avg_frame_rate": "60000/1001",
                    "duration": stream_duration,
                    "bit_rate": stream_bit_rate,
                },
            ],
            "format": {"duration": "13.5", "bit_rate": "800000"},
        }
    )

    assert (metadata.frame_rate_num, metadata.frame_rate_den) == ratio
    assert metadata.duration == duration
    assert metadata.bit_rate == bit_rate
    assert (metadata.codec_name, metadata.pixel_format) == ("h264", "yuv420p")
    assert (metadata.width, metadata.height) == (640, 480)
    assert metadata.raw_probe_data["streams"][1]["r_frame_rate"] == nominal_rate


def test_ffmpeg_report_does_not_use_streamable_fallback_source(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    video = _video_with_initialized_frames(tmp_path, frame_count=3)
    streamable_path = tmp_path / "streamable" / "processed" / "fallback.mp4"
    _write_test_file(streamable_path, b"video")
    video.processed_streamable_relative_path = "streamable/processed/fallback.mp4"
    video.save(update_fields=["processed_streamable_relative_path"])

    probe_data: dict[str, object] = {
        "streams": [
            {
                "codec_type": "video",
                "avg_frame_rate": "50/1",
                "r_frame_rate": "50/1",
            }
        ]
    }

    probed_paths: list[Path] = []

    def fake_probe_video_path(path: Path) -> tuple[bool, dict[str, object], str]:
        probed_paths.append(path)
        return True, probe_data, ""

    monkeypatch.setattr(
        media_integrity,
        "_probe_video_path",
        fake_probe_video_path,
    )

    summary = reconcile_media_integrity(
        dry_run=True,
        video_ids=[video.pk],
        check_ffmpeg_meta=True,
    )

    report = summary.video_reports[0]["ffmpeg_metadata"]
    assert report["source"] == "unavailable"
    assert report["fps_provenance"] == "fps_defaulted"
    assert report["probed_fps"] is None
    assert report["action"] == "fps_defaulted"
    assert report["default_fps"] == 50.0
    assert probed_paths == []


def test_legacy_streamable_probe_reports_removal_only_in_dry_run(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    video = _video_with_initialized_frames(tmp_path, frame_count=3)
    streamable_path = tmp_path / "streamable" / "processed" / "fallback.mp4"
    _write_test_file(
        streamable_path,
        b"corrupt-streamable",
        file_mode=STREAMABLE_FILE_MODE,
    )
    video.processed_streamable_relative_path = "streamable/processed/fallback.mp4"
    video.save(update_fields=["processed_streamable_relative_path"])

    called: list[dict[str, bool]] = []

    def fake_sync(
        video_arg: VideoFile,
        *,
        include_raw: bool,
        include_processed: bool,
        save: bool,
    ) -> list[object]:
        called.append(
            {
                "include_raw": include_raw,
                "include_processed": include_processed,
                "save": save,
            }
        )
        return []

    monkeypatch.setattr(
        media_integrity,
        "sync_video_streamable_artifacts",
        fake_sync,
    )

    summary = reconcile_media_integrity(
        dry_run=True,
        video_ids=[video.pk],
        check_streamable_probe=True,
    )

    assert called == []
    assert summary.streamable_artifacts_checked == 1
    assert summary.streamable_artifacts_repaired == 1
    assert summary.lost_records == 0
    artifact = summary.video_reports[0]["streamable_probe"]["artifacts"][0]
    assert artifact["kind"] == "processed"
    assert artifact["probe_ok"] is False
    assert artifact["action"] == "would_remove_streamable"
    assert artifact["detail"] == "legacy streamable MP4 is not allowed at rest"
