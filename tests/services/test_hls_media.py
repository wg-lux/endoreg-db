# pyright: reportPrivateUsage=false
from __future__ import annotations

import errno
import hashlib
import math
import subprocess
import tempfile
from datetime import timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any, BinaryIO, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import pytest
from django.core.files.base import ContentFile
from django.utils import timezone

from endoreg_db.models import Center, VideoFile
from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
from endoreg_db.services.video_storage import hls_encoding
from endoreg_db.services.streaming import hls_media as hls_media
from endoreg_db.services.video_storage.contracts import VideoStorageNormalizationError
from endoreg_db.utils import transcode_execution
from endoreg_db.utils.ffmpeg_wrapper import resolve_ffmpeg_executable
from endoreg_db.utils.file_operations import atomic_write_file, ensure_directory
from endoreg_db.utils.paths import EndoregPathsModel, get_runtime_paths
from tests.helpers.hls import FakeHlsOutputRecorder

pytestmark = pytest.mark.django_db


def test_output_progress_observes_only_segment_and_playlist_files(
    tmp_path: Path,
) -> None:
    segment = atomic_write_file(destination=tmp_path / "seg_.ts", content=[b"abc"])
    playlist = atomic_write_file(destination=tmp_path / "index.m3u8", content=[b"data"])
    atomic_write_file(destination=tmp_path / "seg_file.TS", content=[b"ignore"])
    ensure_directory(tmp_path / "seg_directory.ts")
    (tmp_path / "seg_broken.ts").symlink_to(tmp_path / "missing")
    (tmp_path / "seg_link.ts").symlink_to(segment)

    assert hls_media._hls_output_progress(
        segment_dir=tmp_path, playlist_path=playlist
    ) == hls_media._HlsOutputProgress(
        file_count=3,
        total_bytes=10,
        latest_mtime_ns=max(segment.stat().st_mtime_ns, playlist.stat().st_mtime_ns),
    )


def test_output_progress_ignores_absent_paths(tmp_path: Path) -> None:
    assert hls_media._hls_output_progress(
        segment_dir=tmp_path / "missing", playlist_path=tmp_path / "missing.m3u8"
    ) == hls_media._HlsOutputProgress(0, 0, 0)


def test_output_progress_propagates_matched_file_stat_errors(tmp_path: Path) -> None:
    loop = tmp_path / "seg_loop.ts"
    loop.symlink_to(loop)
    with pytest.raises(OSError) as exc_info:
        hls_media._hls_output_progress(
            segment_dir=tmp_path, playlist_path=tmp_path / "missing.m3u8"
        )
    assert exc_info.value.errno == errno.ELOOP
    assert exc_info.value.filename == str(loop)


@pytest.mark.parametrize(
    "failure_stage", ["before_publication", "after_file_move", "after_commit"]
)
def test_database_publication_failure_preserves_output_and_redelivers_idempotently(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    from django.db import OperationalError
    from unittest.mock import patch

    video = _create_processed_video(center=hls_center)
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    reservation = hls_media.reserve_hls_materialization_dispatch(video_id=video.pk)
    publish = hls_media._publish_validated_artifact
    commit_files = hls_media._commit_hls_output

    def interrupted_move(*, temp_output_dir: Path, target_dir: Path) -> None:
        commit_files(temp_output_dir=temp_output_dir, target_dir=target_dir)
        raise OperationalError("database disconnected after publication rename")

    def interrupted_publish(
        *,
        video_id: int,
        artifact_kind: hls_media.VideoArtifactKind,
        artifact_id: int,
        expected_key_id: UUID,
        temp_output_dir: Path,
        target_dir: Path,
    ) -> object:
        if failure_stage == "after_file_move":
            with patch.object(
                hls_media, "_commit_hls_output", side_effect=interrupted_move
            ):
                publish(
                    video_id=video_id,
                    artifact_kind=artifact_kind,
                    artifact_id=artifact_id,
                    expected_key_id=expected_key_id,
                    temp_output_dir=temp_output_dir,
                    target_dir=target_dir,
                )
        if failure_stage == "after_commit":
            publish(
                video_id=video_id,
                artifact_kind=artifact_kind,
                artifact_id=artifact_id,
                expected_key_id=expected_key_id,
                temp_output_dir=temp_output_dir,
                target_dir=target_dir,
            )
        raise OperationalError("database acknowledgement lost")

    with (
        patch.object(
            hls_media, "_publish_validated_artifact", side_effect=interrupted_publish
        ),
        pytest.raises(OperationalError),
    ):
        hls_media.materialize_video_hls(
            video.pk,
            reserved_artifact_id=reservation.artifact_id,
            reservation_key_id=reservation.attempt_key_id,
        )
    artifact = VideoHlsArtifact.objects.get(pk=reservation.artifact_id)
    assert artifact.status == (
        "ready" if failure_stage == "after_commit" else "validated"
    )
    result = hls_media.materialize_video_hls(
        video.pk,
        reserved_artifact_id=reservation.artifact_id,
        reservation_key_id=reservation.attempt_key_id,
    )
    assert hls_media.hls_result_is_ready(result.status)
    assert len(fake_hls.source_payloads) == 1
    assert VideoHlsArtifact.objects.filter(video=video).count() == 1
    assert hls_media.get_ready_hls_artifact(video=video).pk == artifact.pk


class PlaintextLeakSpy:
    def __init__(self, *, needle: bytes, roots: tuple[Path, ...]) -> None:
        self.needle = needle
        self.roots = roots
        self._snapshot: dict[Path, tuple[int, int]] = {}

    def __enter__(self) -> "PlaintextLeakSpy":
        self._snapshot = self._snapshot_files()
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if exc_type is None:
            self.assert_no_plaintext_leak()

    def _snapshot_files(self) -> dict[Path, tuple[int, int]]:
        snapshot: dict[Path, tuple[int, int]] = {}
        for root in self.roots:
            if not root.exists():
                continue
            for path in root.rglob("*"):
                if not path.is_file():
                    continue
                try:
                    stat_result = path.stat()
                except OSError:
                    continue
                snapshot[path] = (stat_result.st_mtime_ns, stat_result.st_size)
        return snapshot

    def _new_or_modified_files(self) -> list[Path]:
        changed: list[Path] = []
        after = self._snapshot_files()
        for path, stat_payload in after.items():
            if self._snapshot.get(path) != stat_payload:
                changed.append(path)
        return changed

    def assert_no_plaintext_leak(self) -> None:
        for path in self._new_or_modified_files():
            try:
                with path.open("rb") as handle:
                    while True:
                        chunk = handle.read(1024 * 1024)
                        if not chunk:
                            break
                        assert self.needle not in chunk, (
                            f"Plaintext payload leaked into {path}"
                        )
            except OSError:
                continue


@pytest.fixture
def hls_center() -> Center:
    return Center.objects.create(
        name="hls-materialization-center",
        display_name="HLS Materialization Center",
    )


def _create_processed_video(
    *,
    center: Center,
    payload: bytes = b"plaintext mp4 payload",
) -> VideoFile:
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=hashlib.sha256(payload).hexdigest(),
    )
    cast(Any, video.processed_file).save(
        "hls-source.mp4",
        ContentFile(payload),
        save=True,
    )
    return video


def _create_raw_video(
    *,
    center: Center,
    payload: bytes = b"raw plaintext mp4 payload",
) -> VideoFile:
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=hashlib.sha256(payload).hexdigest(),
    )
    cast(Any, video.raw_file).save(
        "hls-raw-source.mp4",
        ContentFile(payload),
        save=True,
    )
    return video


def test_delete_video_hls_artifacts_removes_complete_raw_tree_only(
    hls_center: Center,
) -> None:
    video = _create_raw_video(center=hls_center, payload=b"raw cleanup source")
    raw_key_id = uuid4()
    processed_key_id = uuid4()
    raw_artifact = VideoHlsArtifact.objects.create(
        video=video,
        artifact_kind=VideoHlsArtifact.ArtifactKind.RAW,
        status=VideoHlsArtifact.Status.MATERIALIZING,
        key_id=raw_key_id,
    )
    processed_artifact = VideoHlsArtifact.objects.create(
        video=video,
        artifact_kind=VideoHlsArtifact.ArtifactKind.PROCESSED,
        status=VideoHlsArtifact.Status.READY,
        key_id=processed_key_id,
    )

    raw_video_dir = hls_media._artifact_target_dir(
        video=video,
        artifact_kind=hls_media.VideoArtifactKind.RAW,
        key_id=raw_key_id,
    ).parent.parent
    stale_raw_dir = raw_video_dir / str(uuid4()) / "v0"
    processed_dir = hls_media._artifact_target_dir(
        video=video,
        artifact_kind=hls_media.VideoArtifactKind.PROCESSED,
        key_id=processed_key_id,
    )
    transient_dirs = (
        hls_media._temporary_key_dir(video_id=int(video.pk), key_id=raw_key_id),
        hls_media._temporary_plaintext_source_dir(
            video_id=int(video.pk), key_id=raw_key_id
        ),
        hls_media._temporary_output_dir(video_id=int(video.pk), key_id=raw_key_id),
    )
    for directory in (stale_raw_dir, processed_dir, *transient_dirs):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "payload.bin").write_bytes(b"payload")
    (transient_dirs[0] / "hls.key").write_bytes(b"secret key")
    (transient_dirs[0] / "key_info.txt").write_text("key info")

    removed = hls_media.delete_video_hls_artifacts(video, artifact_kind="raw")

    assert removed is True
    assert not raw_video_dir.exists()
    assert all(not directory.exists() for directory in transient_dirs)
    assert not VideoHlsArtifact.objects.filter(pk=raw_artifact.pk).exists()
    assert processed_dir.exists()
    assert VideoHlsArtifact.objects.filter(pk=processed_artifact.pk).exists()


def test_ffmpeg_hls_command_uses_clinical_quality_h264_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        hls_media.ffmpeg_wrapper,
        "resolve_ffmpeg_executable",
        lambda: "/usr/bin/ffmpeg",
    )
    monkeypatch.setattr(hls_media, "get_ffmpeg_thread_count", lambda: 3)

    command = hls_media._ffmpeg_command(
        key_info_path=Path("/tmp/key_info.txt"),
        segment_pattern=Path("/tmp/seg_%03d.ts"),
        playlist_path=Path("/tmp/playlist.m3u8"),
        segment_base_url="/media/videos/1/hls/",
        encoding_profile=hls_media.configured_hls_encoding_profile(),
        input_arg="pipe:0",
    )

    assert command == [
        "/usr/bin/ffmpeg",
        "-hide_banner",
        "-y",
        "-i",
        "pipe:0",
        "-map",
        "0:v:0",
        "-codec:v",
        "libx264",
        "-threads",
        "3",
        "-preset",
        "medium",
        "-crf",
        "18",
        "-profile:v",
        "high",
        "-maxrate",
        "12000000",
        "-bufsize",
        "24000000",
        "-pix_fmt",
        "yuv420p",
        "-vf",
        "scale=iw:ih:in_range=auto:out_range=full,format=yuv420p",
        "-color_range",
        "pc",
        "-fps_mode",
        "passthrough",
        "-enc_time_base",
        "demux",
        "-an",
        "-f",
        "hls",
        "-hls_time",
        "4",
        "-hls_playlist_type",
        "vod",
        "-hls_key_info_file",
        "/tmp/key_info.txt",
        "-hls_base_url",
        "/media/videos/1/hls/",
        "-hls_segment_filename",
        "/tmp/seg_%03d.ts",
        "/tmp/playlist.m3u8",
    ]


@pytest.mark.parametrize(
    "segment_name",
    [
        "",
        "seg_000.TS",
        "seg_000.ts/",
        "seg_nested/seg_000.ts",
        r"seg_nested\seg_000.ts",
    ],
)
def test_segment_request_refuses_invalid_basenames_before_path_lookup(
    segment_name: str,
) -> None:
    with pytest.raises(ValueError, match="Invalid HLS segment name"):
        hls_media.hls_segment_path(VideoHlsArtifact(), segment_name)


def _extract_hls_key_uri(playlist_text: str) -> str:
    key_uri_marker = 'URI="'
    for line in playlist_text.splitlines():
        if not line.startswith("#EXT-X-KEY:"):
            continue
        value_start = line.find(key_uri_marker)
        if value_start < 0:
            continue
        value_start += len(key_uri_marker)
        value_end = line.find('"', value_start)
        if value_end < 0:
            continue
        return line[value_start:value_end]
    raise AssertionError("HLS playlist does not contain an EXT-X-KEY URI")


def _playlist_segment_uris(playlist_text: str) -> list[str]:
    return [
        line
        for line in playlist_text.splitlines()
        if line.strip() and not line.startswith("#")
    ]


def _assert_api_rooted_relative_uri(uri: str) -> None:
    parsed_uri = urlsplit(uri)
    assert parsed_uri.scheme == ""
    assert parsed_uri.netloc == ""
    assert parsed_uri.path.startswith("/endoreg-api/")


def _write_tiny_ffmpeg_mp4(
    output_path: Path, *, pixel_format: str = "yuv420p", frame_rate: str = "5"
) -> None:
    ffmpeg_executable = resolve_ffmpeg_executable()
    if ffmpeg_executable is None:
        pytest.skip("ffmpeg executable is not available")

    command = [
        ffmpeg_executable,
        "-hide_banner",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"testsrc=size=64x64:rate={frame_rate}:duration=1",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=channel_layout=mono:sample_rate=8000",
        "-shortest",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        pixel_format,
        "-c:a",
        "aac",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    completed = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode("utf-8", errors="replace")


def test_materialize_video_hls_streams_decrypted_source_and_cleans_temp_key(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source_payload = b"source payload that should only exist in the stream"
    video = _create_processed_video(center=hls_center, payload=source_payload)
    paths = get_runtime_paths()
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    # Keep both the cached Python default and the process environment local.
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setenv("TMPDIR", str(tmp_path))

    with PlaintextLeakSpy(
        needle=source_payload,
        roots=(
            paths.transcoding,
            paths.streamable_videos_processed_media / "hls" / str(video.uuid),
            tmp_path,
        ),
    ):
        result = hls_media.materialize_video_hls(video.pk, artifact_kind="processed")

    assert result.status == "materialized"
    assert fake_hls.source_payloads == [source_payload]
    assert fake_hls.key_info_records
    key_record = fake_hls.key_info_records[0]
    assert (
        key_record.key_uri
        == f"/endoreg-api/media/videos/{video.pk}/hls/key/{key_record.key_path.parent.name}/"
    )
    assert fake_hls.content_key_payloads[0] != source_payload
    assert len(fake_hls.content_key_payloads[0]) == hls_media.HLS_CONTENT_KEY_BYTES
    assert len(key_record.iv_hex) == hls_media.HLS_IV_HEX_LENGTH
    assert all(not record.key_path.exists() for record in fake_hls.key_info_records)

    artifact = VideoHlsArtifact.objects.get(video=video, artifact_kind="processed")
    assert artifact.status == VideoHlsArtifact.Status.READY.value
    assert artifact.key_ciphertext is not None
    assert artifact.key_nonce is not None
    assert hls_media.unwrap_hls_content_key(artifact) != source_payload

    temp_key_dir = (
        paths.transcoding / "hls_key_material" / str(video.pk) / result.key_id
    )
    assert not temp_key_dir.exists()
    temp_output_dir = paths.transcoding / "hls_output" / str(video.pk) / result.key_id
    assert not temp_output_dir.exists()

    segment_dir = Path(paths.storage / result.segment_directory_relative_path)
    assert (segment_dir / "seg_000.ts").exists()
    assert not list(segment_dir.glob("*.key"))


def test_hls_dispatch_reservation_deduplicates_queued_artifact(
    hls_center: Center,
) -> None:
    video = _create_processed_video(center=hls_center)

    first = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
    )
    second = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
    )

    assert first.status == "queued"
    assert second.status == "already_queued"
    assert first.artifact_id == second.artifact_id
    assert first.attempt_key_id == second.attempt_key_id
    artifact = VideoHlsArtifact.objects.get(pk=first.artifact_id)
    assert artifact.status == VideoHlsArtifact.Status.QUEUED.value


def test_late_hls_delivery_cannot_claim_replacement_reservation(
    hls_center: Center,
) -> None:
    video = _create_processed_video(center=hls_center)
    first = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
    )
    stale_at = timezone.now() - timedelta(
        seconds=getattr(hls_media, "get_ffmpeg_transcode_timeout_seconds")()
        + hls_media.HLS_MATERIALIZATION_STALE_GRACE_SECONDS
        + 1
    )
    VideoHlsArtifact.objects.filter(pk=first.artifact_id).update(updated_at=stale_at)
    replacement = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
    )

    with pytest.raises(RuntimeError, match="no longer active"):
        hls_media.materialize_video_hls(
            video.pk,
            artifact_kind="processed",
            reserved_artifact_id=first.artifact_id,
            reservation_key_id=first.attempt_key_id,
        )

    replacement_artifact = VideoHlsArtifact.objects.get(pk=replacement.artifact_id)
    assert replacement_artifact.status == VideoHlsArtifact.Status.QUEUED.value
    assert replacement_artifact.key_id == replacement.attempt_key_id


def test_hls_dispatch_reservation_replaces_stale_materializing_artifact(
    hls_center: Center,
) -> None:
    video = _create_processed_video(center=hls_center)
    artifact = VideoHlsArtifact.objects.create(
        video=video,
        artifact_kind=VideoHlsArtifact.ArtifactKind.PROCESSED.value,
        status=VideoHlsArtifact.Status.MATERIALIZING.value,
    )
    stale_at = timezone.now() - timedelta(
        seconds=getattr(hls_media, "get_ffmpeg_transcode_timeout_seconds")()
        + hls_media.HLS_MATERIALIZATION_STALE_GRACE_SECONDS
        + 1
    )
    VideoHlsArtifact.objects.filter(pk=artifact.pk).update(updated_at=stale_at)

    reservation = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
    )

    artifact.refresh_from_db()
    assert reservation.status == "queued"
    assert reservation.artifact_id != artifact.pk
    artifact.refresh_from_db()
    assert artifact.status == VideoHlsArtifact.Status.FAILED.value
    assert artifact.error_code == VideoHlsArtifact.ErrorCode.STALE_ATTEMPT.value


def test_hls_dispatch_reservation_replaces_stale_queued_artifact(
    hls_center: Center,
) -> None:
    video = _create_processed_video(center=hls_center)
    artifact = VideoHlsArtifact.objects.create(
        video=video,
        artifact_kind=VideoHlsArtifact.ArtifactKind.PROCESSED.value,
        status=VideoHlsArtifact.Status.QUEUED.value,
    )
    stale_at = timezone.now() - timedelta(
        seconds=getattr(hls_media, "get_ffmpeg_transcode_timeout_seconds")()
        + hls_media.HLS_MATERIALIZATION_STALE_GRACE_SECONDS
        + 1
    )
    VideoHlsArtifact.objects.filter(pk=artifact.pk).update(updated_at=stale_at)

    reservation = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
    )

    artifact.refresh_from_db()
    assert reservation.status == "queued"
    assert reservation.artifact_id != artifact.pk
    artifact.refresh_from_db()
    assert artifact.status == VideoHlsArtifact.Status.FAILED.value
    assert artifact.error_code == VideoHlsArtifact.ErrorCode.STALE_ATTEMPT.value


def test_stale_forced_queue_preserves_active_attempt_and_previous_ready_artifact(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(center=hls_center, payload=b"stable ready source")
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    ready_result = hls_media.materialize_video_hls(
        video.pk,
        artifact_kind="processed",
    )
    first_reservation = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
        force=True,
    )
    stale_at = timezone.now() - timedelta(
        seconds=getattr(hls_media, "get_ffmpeg_transcode_timeout_seconds")()
        + hls_media.HLS_MATERIALIZATION_STALE_GRACE_SECONDS
        + 1
    )
    VideoHlsArtifact.objects.filter(pk=first_reservation.artifact_id).update(
        updated_at=stale_at
    )

    second_reservation = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
        force=True,
    )

    active_artifact = VideoHlsArtifact.objects.get(pk=first_reservation.artifact_id)
    ready_artifact = VideoHlsArtifact.objects.get(
        video=video,
        artifact_kind=VideoHlsArtifact.ArtifactKind.PROCESSED.value,
        status=VideoHlsArtifact.Status.READY.value,
    )
    assert first_reservation.status == "queued"
    assert second_reservation.status == "queued"
    assert second_reservation.artifact_id != first_reservation.artifact_id
    assert active_artifact.status == VideoHlsArtifact.Status.FAILED.value
    assert active_artifact.error_code == VideoHlsArtifact.ErrorCode.STALE_ATTEMPT.value
    assert str(ready_artifact.key_id) == ready_result.key_id
    assert ready_artifact.playlist_relative_path == ready_result.playlist_relative_path
    assert (
        ready_artifact.segment_directory_relative_path
        == ready_result.segment_directory_relative_path
    )


def test_queued_hls_worker_claims_reservation_and_materializes(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(center=hls_center)
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    reservation = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
    )

    result = hls_media.materialize_video_hls(
        video.pk,
        artifact_kind="processed",
        reserved_artifact_id=reservation.artifact_id,
        reservation_key_id=reservation.attempt_key_id,
    )

    assert reservation.status == "queued"
    assert result.status == "materialized"
    artifact = VideoHlsArtifact.objects.get(pk=reservation.artifact_id)
    assert artifact.status == VideoHlsArtifact.Status.READY.value
    assert str(artifact.key_id) == result.key_id


@pytest.mark.parametrize("replace_source", [False, True])
def test_import_claims_queued_hls_and_fences_delayed_delivery(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
    replace_source: bool,
) -> None:
    video = _create_processed_video(center=hls_center)
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    reservation = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
    )
    if replace_source:
        cast(Any, video.processed_file).save(
            "replacement.mp4", ContentFile(b"replacement generation"), save=True
        )

    result = hls_media.materialize_video_hls(
        video.pk,
        artifact_kind="processed",
        force=True,
        claim_queued=True,
    )
    assert result.status == "materialized"
    assert result.key_id != str(reservation.attempt_key_id)
    with pytest.raises(RuntimeError, match="does not own"):
        hls_media.materialize_video_hls(
            video.pk,
            artifact_kind="processed",
            reserved_artifact_id=reservation.artifact_id,
            reservation_key_id=reservation.attempt_key_id,
        )
    artifact = VideoHlsArtifact.objects.get(pk=reservation.artifact_id)
    assert artifact.status == VideoHlsArtifact.Status.READY.value
    assert str(artifact.key_id) == result.key_id
    assert len(fake_hls.source_payloads) == 1


def test_completed_hls_reservation_redelivery_is_idempotent(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(center=hls_center)
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    reservation = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
    )
    for expected in ("materialized", "already_ready"):
        result = hls_media.materialize_video_hls(
            video.pk,
            artifact_kind="processed",
            reserved_artifact_id=reservation.artifact_id,
            reservation_key_id=reservation.attempt_key_id,
        )
        assert result.status == expected
    assert len(fake_hls.source_payloads) == 1


def test_redelivered_hls_task_reclaims_stale_matching_attempt(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(center=hls_center)
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    reservation = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
    )
    VideoHlsArtifact.objects.filter(pk=reservation.artifact_id).update(
        status=VideoHlsArtifact.Status.MATERIALIZING.value,
        updated_at=timezone.now()
        - timedelta(
            seconds=getattr(hls_media, "get_ffmpeg_transcode_timeout_seconds")()
            + hls_media.HLS_MATERIALIZATION_STALE_GRACE_SECONDS
            + 1
        ),
    )

    result = hls_media.materialize_video_hls(
        video.pk,
        artifact_kind="processed",
        reserved_artifact_id=reservation.artifact_id,
        reservation_key_id=reservation.attempt_key_id,
    )

    artifact = VideoHlsArtifact.objects.get(pk=reservation.artifact_id)
    assert result.status == "materialized"
    assert artifact.status == VideoHlsArtifact.Status.READY.value
    assert artifact.key_id == reservation.attempt_key_id


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("claim_queued", [False, True])
def test_active_hls_materialization_is_not_stolen(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
    force: bool,
    claim_queued: bool,
) -> None:
    video = _create_processed_video(center=hls_center)
    active_key_id = uuid4()
    artifact = VideoHlsArtifact.objects.create(
        video=video,
        artifact_kind=VideoHlsArtifact.ArtifactKind.PROCESSED.value,
        status=VideoHlsArtifact.Status.MATERIALIZING.value,
        key_id=active_key_id,
        key_ciphertext=b"active wrapped key",
        key_nonce=b"n" * 12,
        iv_hex="1" * 32,
    )
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)

    result = hls_media.materialize_video_hls(
        video.pk,
        artifact_kind="processed",
        force=force,
        claim_queued=claim_queued,
    )

    artifact.refresh_from_db()
    assert result.status == "already_materializing"
    assert artifact.status == VideoHlsArtifact.Status.MATERIALIZING.value
    assert artifact.key_id == active_key_id
    assert fake_hls.source_payloads == []


def test_stale_hls_worker_cannot_overwrite_new_owner(
    hls_center: Center,
) -> None:
    video = _create_processed_video(center=hls_center)
    stale_key_id = uuid4()
    new_key_id = uuid4()
    artifact = VideoHlsArtifact.objects.create(
        video=video,
        artifact_kind=VideoHlsArtifact.ArtifactKind.PROCESSED.value,
        status=VideoHlsArtifact.Status.MATERIALIZING.value,
        key_id=stale_key_id,
        key_ciphertext=b"stale wrapped key",
        key_nonce=b"s" * 12,
        iv_hex="1" * 32,
    )
    stale_at = timezone.now() - timedelta(
        seconds=getattr(hls_media, "get_ffmpeg_transcode_timeout_seconds")()
        + hls_media.HLS_MATERIALIZATION_STALE_GRACE_SECONDS
        + 1
    )
    VideoHlsArtifact.objects.filter(pk=artifact.pk).update(updated_at=stale_at)

    prepared = cast(Any, hls_media)._prepare_artifact_record(
        video_id=video.pk,
        artifact_kind=cast(Any, hls_media).VideoArtifactKind.PROCESSED,
        source_file_name=str(video.processed_file.name),
        source_generation_id=uuid4(),
        source_content_hash=hashlib.sha256(b"plaintext mp4 payload").hexdigest(),
        requested_encoding_profile_name="clinical_h264_libx264_crf_v1",
        key_id=new_key_id,
        key_ciphertext=b"new wrapped key",
        key_nonce=b"n" * 12,
        iv_hex="2" * 32,
        force=False,
    )

    assert prepared.should_materialize is True
    with pytest.raises(RuntimeError, match="ownership was lost"):
        cast(Any, hls_media)._mark_artifact_validated(
            artifact_id=artifact.pk,
            expected_key_id=stale_key_id,
            segment_count=1,
        )
    marked_failed = cast(Any, hls_media)._mark_artifact_failed(
        artifact_id=artifact.pk,
        expected_key_id=stale_key_id,
        expected_status=VideoHlsArtifact.Status.MATERIALIZING.value,
    )

    artifact.refresh_from_db()
    current_owner = VideoHlsArtifact.objects.get(pk=prepared.artifact_id)
    assert marked_failed is False
    assert artifact.status == VideoHlsArtifact.Status.FAILED.value
    assert artifact.error_code == VideoHlsArtifact.ErrorCode.STALE_ATTEMPT.value
    assert current_owner.status == VideoHlsArtifact.Status.MATERIALIZING.value
    assert current_owner.key_id == new_key_id
    assert current_owner.key_ciphertext == b"new wrapped key"


@pytest.mark.parametrize("owns_attempt", [False, True])
def test_stale_recovery_cleans_only_once_and_only_while_owned(
    hls_center: Center, monkeypatch: pytest.MonkeyPatch, owns_attempt: bool
) -> None:
    from django.test import TestCase
    from unittest.mock import Mock

    video = _create_processed_video(center=hls_center)
    artifact = VideoHlsArtifact.objects.create(
        video=video, artifact_kind="processed", status="materializing"
    )
    artifact.updated_at = hls_media.hls_materialization_stale_before() - timedelta(
        seconds=1
    )
    if not owns_attempt:
        VideoHlsArtifact.objects.filter(pk=artifact.pk).update(key_id=uuid4())
    cleanup = Mock()
    monkeypatch.setattr(hls_media, "cleanup_transient_hls_artifact", cleanup)

    with TestCase.captureOnCommitCallbacks(execute=True):
        results = [
            hls_media._recover_stale_in_flight_artifact(
                artifact,
                video_id=video.pk,
                artifact_kind=hls_media.VideoArtifactKind.PROCESSED,
            )
            for _ in range(2)
        ]

    assert results == [owns_attempt, False]
    assert cleanup.call_count == int(owns_attempt)
    artifact.refresh_from_db()
    assert artifact.status == ("failed" if owns_attempt else "materializing")


@pytest.mark.parametrize(
    "missing_file",
    [
        "playlist.m3u8",
        "seg_000.ts",
        "empty_segment",
        "wrong_key",
        "foreign_segment",
        "truncated",
    ],
)
def test_missing_hls_derivative_recovers_in_one_call_and_then_reuses(
    hls_center: Center, monkeypatch: pytest.MonkeyPatch, missing_file: str
) -> None:
    video = _create_processed_video(center=hls_center)
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    first = hls_media.materialize_video_hls(video.pk)
    output = (
        EndoregPathsModel.from_environment().storage
        / first.segment_directory_relative_path
    )
    playlist = output / "playlist.m3u8"
    if missing_file == "empty_segment":
        atomic_write_file(destination=output / "seg_000.ts", content=[b""])
    elif missing_file in {"wrong_key", "foreign_segment", "truncated"}:
        old, new = {
            "wrong_key": (b"/key/", b"/other/"),
            "foreign_segment": (b"/segments/", b"/foreign/"),
            "truncated": (b"#EXT-X-ENDLIST", b""),
        }[missing_file]
        atomic_write_file(
            destination=playlist, content=[playlist.read_bytes().replace(old, new)]
        )
    else:
        hls_media.safe_unlink_file(output / missing_file)

    recovered = hls_media.materialize_video_hls(video.pk)
    reused = hls_media.materialize_video_hls(video.pk)

    assert recovered.status == "materialized"
    assert recovered.key_id != first.key_id
    assert reused.status == "already_ready"
    assert reused.key_id == recovered.key_id
    assert len(fake_hls.source_payloads) == 2
    old = VideoHlsArtifact.objects.get(key_id=first.key_id)
    assert old.error_code == VideoHlsArtifact.ErrorCode.INCONSISTENT_ARTIFACT.value


def test_force_materialize_video_hls_removes_replaced_artifact_directory(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_payload = b"first encrypted processed file source"
    second_payload = b"second encrypted processed file source"
    video = _create_processed_video(center=hls_center, payload=first_payload)
    paths = EndoregPathsModel.from_environment()
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)

    first = hls_media.materialize_video_hls(video.pk, artifact_kind="processed")
    first_segment_dir = Path(paths.storage / first.segment_directory_relative_path)
    assert first_segment_dir.exists()

    cast(Any, video.processed_file).save(
        "hls-source-reimport.mp4",
        ContentFile(second_payload),
        save=True,
    )

    second = hls_media.materialize_video_hls(
        video.pk,
        artifact_kind="processed",
        force=True,
    )
    second_segment_dir = Path(paths.storage / second.segment_directory_relative_path)

    assert second.status == "materialized"
    assert second.key_id != first.key_id
    assert fake_hls.source_payloads == [first_payload, second_payload]
    assert not first_segment_dir.exists()
    assert second_segment_dir.exists()


@pytest.mark.parametrize("artifact_kind", ["raw", "processed"])
@pytest.mark.parametrize("terminal_status", ["failed", "superseded"])
def test_ready_hls_reuse_does_not_require_cleanup_admission(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
    artifact_kind: str,
    terminal_status: str,
) -> None:
    from endoreg_db.exceptions import MediaOperationDeferred
    from endoreg_db.services.media.operation_gate import create_video_stream_lease

    create_video = (
        _create_raw_video if artifact_kind == "raw" else _create_processed_video
    )
    video = create_video(center=hls_center)
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    ready = hls_media.materialize_video_hls(video.pk, artifact_kind=artifact_kind)
    previous = VideoHlsArtifact.objects.create(
        video=video,
        artifact_kind=artifact_kind,
        status=terminal_status,
        error_code=(
            VideoHlsArtifact.ErrorCode.MATERIALIZATION_FAILED.value
            if terminal_status == "failed"
            else VideoHlsArtifact.ErrorCode.NONE.value
        ),
    )
    staging = hls_media._temporary_output_dir(video_id=video.pk, key_id=previous.key_id)
    staging.mkdir(parents=True)
    retained = staging / "seg_000.ts"
    retained.write_bytes(b"previous attempt")
    create_video_stream_lease(video, file_type=artifact_kind)

    reused = hls_media.materialize_video_hls(video.pk, artifact_kind=artifact_kind)

    assert reused.status == "already_ready"
    assert reused.key_id == ready.key_id
    assert len(fake_hls.source_payloads) == 1
    assert retained.read_bytes() == b"previous attempt"
    with pytest.raises(MediaOperationDeferred):
        hls_media.materialize_video_hls(
            video.pk, artifact_kind=artifact_kind, force=True
        )
    assert len(fake_hls.source_payloads) == 1


def test_import_hls_reuses_raw_when_processed_generation_changes(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from endoreg_db.import_files.file_storage.state_management import ensure_video_hls

    video = _create_raw_video(center=hls_center, payload=b"unchanged raw")
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    raw = hls_media.materialize_video_hls(video.pk, artifact_kind="raw")
    for payload in (b"first processed", b"replacement processed"):
        video.processed_file.save("processed.mp4", ContentFile(payload), save=True)
        ensure_video_hls(video)
        ensure_video_hls(video)

    assert fake_hls.source_payloads == [
        b"unchanged raw",
        b"first processed",
        b"replacement processed",
    ]
    assert (
        str(hls_media.get_ready_hls_artifact(video=video, artifact_kind="raw").key_id)
        == raw.key_id
    )


def test_materialize_video_hls_rebuilds_when_source_file_name_changes(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(center=hls_center, payload=b"first source")
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)

    first = hls_media.materialize_video_hls(video.pk, artifact_kind="processed")
    cast(Any, video.processed_file).save(
        "replacement-source.mp4",
        ContentFile(b"replacement source"),
        save=True,
    )

    second = hls_media.materialize_video_hls(
        video.pk,
        artifact_kind="processed",
    )

    assert first.status == "materialized"
    assert second.status == "materialized"
    assert second.key_id != first.key_id
    assert fake_hls.source_payloads == [b"first source", b"replacement source"]


def test_force_materialize_video_hls_keeps_new_artifact_when_old_cleanup_fails(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(center=hls_center, payload=b"first source")
    paths = EndoregPathsModel.from_environment()
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    first = hls_media.materialize_video_hls(video.pk, artifact_kind="processed")
    cleanup = hls_media._cleanup_replaced_artifact

    def fail_cleanup(snapshot: object) -> None:
        raise OSError("old cleanup failed")

    monkeypatch.setattr(hls_media, "_cleanup_replaced_artifact", fail_cleanup)
    with pytest.raises(OSError, match="old cleanup failed"):
        hls_media.materialize_video_hls(video.pk, artifact_kind="processed", force=True)
    ready = VideoHlsArtifact.objects.get(video=video, status="ready")
    assert str(ready.key_id) != first.key_id
    assert (
        paths.storage / ready.segment_directory_relative_path / "seg_000.ts"
    ).exists()
    assert len(fake_hls.source_payloads) == 2

    # Repeated force requests cannot allocate another generation while retirement fails.
    with pytest.raises(OSError, match="old cleanup failed"):
        hls_media.materialize_video_hls(video.pk, artifact_kind="processed", force=True)
    assert len(fake_hls.source_payloads) == 2
    monkeypatch.setattr(hls_media, "_cleanup_replaced_artifact", cleanup)
    from endoreg_db.exceptions import MediaOperationDeferred
    from endoreg_db.models.media.operation_lease import MediaOperationLease

    lease = MediaOperationLease.objects.create(
        video=video,
        lease_type=MediaOperationLease.LEASE_STREAM,
        expires_at=timezone.now() + timedelta(minutes=1),
    )
    reused = hls_media.materialize_video_hls(video.pk, artifact_kind="processed")
    assert reused.status == "already_ready"
    assert reused.key_id == str(ready.key_id)
    with pytest.raises(MediaOperationDeferred, match="HLS cleanup deferred"):
        hls_media.materialize_video_hls(video.pk, artifact_kind="processed", force=True)
    assert (paths.storage / first.segment_directory_relative_path).exists()
    assert VideoHlsArtifact.objects.filter(video=video).count() == 2
    lease.delete()
    hls_media._retry_superseded_hls_cleanup(
        video_id=video.pk, artifact_kind=hls_media.VideoArtifactKind.PROCESSED
    )
    result = hls_media.materialize_video_hls(video.pk, artifact_kind="processed")
    assert result.status == "already_ready"
    assert VideoHlsArtifact.objects.filter(video=video).count() == 1
    assert not (paths.storage / first.segment_directory_relative_path).exists()


def test_repeated_hls_materialization_retires_previous_generations(
    hls_center: Center, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = _create_processed_video(center=hls_center)
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    paths = EndoregPathsModel.from_environment()
    previous: Path | None = None
    for _ in range(4):
        result = hls_media.materialize_video_hls(video.pk, force=True)
        current = paths.storage / result.segment_directory_relative_path
        assert current.is_dir()
        if previous is not None:
            assert not previous.exists()
        assert VideoHlsArtifact.objects.filter(video=video).count() == 1
        previous = current


def test_failed_forced_queue_attempt_preserves_previous_ready_artifact(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(center=hls_center, payload=b"stable source")
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    ready_result = hls_media.materialize_video_hls(
        video.pk,
        artifact_kind="processed",
    )
    reservation = hls_media.reserve_hls_materialization_dispatch(
        video_id=video.pk,
        artifact_kind="processed",
        force=True,
    )

    def fail_ffmpeg(**_kwargs: object) -> None:
        raise RuntimeError("forced retry failed: private.mp4 token=secret")

    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fail_ffmpeg)

    with pytest.raises(RuntimeError, match="forced retry failed"):
        hls_media.materialize_video_hls(
            video.pk,
            artifact_kind="processed",
            force=True,
            reserved_artifact_id=reservation.artifact_id,
            reservation_key_id=reservation.attempt_key_id,
        )

    failed_artifact = VideoHlsArtifact.objects.get(pk=reservation.artifact_id)
    ready_artifact = VideoHlsArtifact.objects.get(
        video=video,
        artifact_kind=VideoHlsArtifact.ArtifactKind.PROCESSED.value,
        status=VideoHlsArtifact.Status.READY.value,
    )
    assert reservation.status == "queued"
    assert failed_artifact.status == VideoHlsArtifact.Status.FAILED.value
    assert failed_artifact.error_code == (
        VideoHlsArtifact.ErrorCode.MATERIALIZATION_FAILED.value
    )
    assert str(ready_artifact.key_id) == ready_result.key_id
    assert ready_artifact.playlist_relative_path == ready_result.playlist_relative_path
    assert (
        ready_artifact.segment_directory_relative_path
        == ready_result.segment_directory_relative_path
    )
    assert failed_artifact.last_error == "materialization_failed"


def test_materialized_playlist_uses_api_rooted_relative_key_and_segment_uris(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(
        center=hls_center,
        payload=b"same origin playlist uri contract",
    )
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)

    result = hls_media.materialize_video_hls(video.pk, artifact_kind="processed")

    paths = EndoregPathsModel.from_environment()
    playlist_path = Path(paths.storage / result.playlist_relative_path)
    playlist_text = playlist_path.read_text(encoding="utf-8")
    key_uri = _extract_hls_key_uri(playlist_text)
    segment_uris = _playlist_segment_uris(playlist_text)
    expected_key_uri = f"/endoreg-api/media/videos/{video.pk}/hls/key/{result.key_id}/"
    expected_segment_uri = (
        f"/endoreg-api/media/videos/{video.pk}/hls/segments/{result.key_id}/seg_000.ts"
    )

    assert key_uri == expected_key_uri
    assert segment_uris == [expected_segment_uri]
    for uri in [key_uri, *segment_uris]:
        _assert_api_rooted_relative_uri(uri)


def test_local_validation_playlist_preserves_timing_and_public_bytes() -> None:
    directory = get_runtime_paths().transcoding / str(uuid4())
    playlist_path = directory / "playlist.m3u8"
    key = bytes(hls_media.HLS_CONTENT_KEY_BYTES)
    _, key_info_path = hls_media._write_transient_key_files(
        temp_dir=directory,
        cek=key,
        key_uri="/endoreg-api/media/key",
        iv_hex="00" * hls_media.HLS_CONTENT_KEY_BYTES,
    )
    segment_payload = b"segment"
    atomic_write_file(
        destination=directory / "seg_000.ts",
        content=(segment_payload,),
        required_bytes=len(segment_payload),
    )
    playlist = (
        b"#EXTM3U\r\n"
        b'#EXT-X-KEY:METHOD=AES-128,URI="/endoreg-api/media/key",IV=0x01\r\n'
        b"#EXTINF:4.250,\r\n"
        b"/endoreg-api/media/segments/seg_000.ts?generation=3\r\n"
        b"#EXT-X-ENDLIST\r\n"
    )
    atomic_write_file(
        destination=playlist_path, content=(playlist,), required_bytes=len(playlist)
    )

    validation_path = hls_media._local_hls_validation_playlist(
        playlist_path=playlist_path, key_info_path=key_info_path
    )

    assert validation_path.read_bytes() == (
        b"#EXTM3U\n"
        b'#EXT-X-KEY:METHOD=AES-128,URI="./.profile-validation.key",IV=0x01\n'
        b"#EXTINF:4.250,\n"
        b"seg_000.ts\n"
        b"#EXT-X-ENDLIST\n"
    )
    assert (directory / ".profile-validation.key").read_bytes() == key
    assert playlist_path.read_bytes() == playlist


def test_materialize_video_hls_ignores_existing_processed_streamable_source(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canonical_payload = b"canonical field file source"
    video = _create_processed_video(
        center=hls_center,
        payload=canonical_payload,
    )
    paths = EndoregPathsModel.from_environment()
    streamable_relative_path = "streamable_videos/processed/hls-streamable-source.mp4"
    streamable_path = paths.storage / streamable_relative_path
    streamable_path.parent.mkdir(parents=True, exist_ok=True)
    streamable_payload = b"existing processed streamable payload"
    streamable_path.write_bytes(streamable_payload)
    video.processed_streamable_relative_path = streamable_relative_path
    video.save(update_fields=["processed_streamable_relative_path"])

    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)

    result = hls_media.materialize_video_hls(video.pk, artifact_kind="processed")

    assert result.status == "materialized"
    assert fake_hls.source_payloads == [canonical_payload]


@pytest.mark.ffmpeg
@pytest.mark.parametrize("corrupt_timestamp", [False, True])
@pytest.mark.parametrize(
    "frame_rate", ["60000/1001", "60", "120000/1001", "120", "240"]
)
def test_hls_nominal_rate_estimate_does_not_replace_timestamp_proof(
    hls_center: Center,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    corrupt_timestamp: bool,
    frame_rate: str,
) -> None:
    from endoreg_db.schemas.video_storage import (
        FramePresentationTimestamp,
        VideoArtifactProbe,
    )
    from endoreg_db.utils.video.command_construction import FFprobeInputPolicy
    from endoreg_db.services.video_storage.workflow import normalize_video_file

    monkeypatch.setattr(
        hls_media.ffmpeg_wrapper, "get_stream_info", transcode_execution.get_stream_info
    )
    source = tmp_path / "fractional-rate.mp4"
    # Force the import's real storage-normalization transcode, retaining cadence.
    _write_tiny_ffmpeg_mp4(source, pixel_format="yuv444p", frame_rate=frame_rate)
    before = hls_media.probe_video_frame_timestamps(source, require_original_pts=True)
    evidence = normalize_video_file(
        input_path=source, reference_path=source, quality_mode="quality", force_cpu=True
    )
    after = hls_media.probe_video_frame_timestamps(source, require_original_pts=True)
    assert evidence.source.pixel_format == "yuv444p"
    assert evidence.output.pixel_format in {"yuv420p", "yuvj420p"}
    assert evidence.output.timeline.frame_count == len(before) == len(after)
    assert [frame.presentation_time_seconds for frame in before] == [
        frame.presentation_time_seconds for frame in after
    ]
    video = _create_processed_video(center=hls_center, payload=source.read_bytes())
    probe = hls_media.probe_video_artifact
    timestamps = hls_media.probe_video_frame_timestamps
    observed_rates: list[float] = []

    def estimated_probe(
        path: Path, *, input_policy: FFprobeInputPolicy = FFprobeInputPolicy.DEFAULT
    ) -> VideoArtifactProbe:
        result = probe(path, input_policy=input_policy)
        if input_policy == FFprobeInputPolicy.TRUSTED_LOCAL_HLS:
            # Transport-stream rate metadata may differ from the decoded cadence.
            return result.model_copy(
                update={
                    "timeline": result.timeline.model_copy(
                        update={
                            "fps_num": math.ceil(Fraction(frame_rate)) - 1,
                            "fps_den": 1,
                        }
                    )
                }
            )
        observed_rates.append(result.timeline.nominal_fps)
        return result

    def decoded_timestamps(
        path: Path, *, require_original_pts: bool = False
    ) -> list[FramePresentationTimestamp]:
        result = timestamps(path, require_original_pts=require_original_pts)
        if corrupt_timestamp and path.suffix == ".m3u8":
            result[-1] = result[-1].model_copy(
                update={
                    "presentation_timestamp": result[-1].presentation_timestamp + 9000,
                }
            )
        return result

    monkeypatch.setattr(hls_media, "probe_video_artifact", estimated_probe)
    monkeypatch.setattr(hls_media, "probe_video_frame_timestamps", decoded_timestamps)
    if corrupt_timestamp:
        with pytest.raises(ValueError, match="decoded output presentation timestamp"):
            hls_media.materialize_video_hls(video.pk)
        assert not VideoHlsArtifact.objects.filter(video=video, status="ready").exists()
    else:
        assert hls_media.materialize_video_hls(video.pk).status == "materialized"
        assert VideoHlsArtifact.objects.get(video=video).status == "ready"
    assert observed_rates and math.isclose(
        observed_rates[0], float(Fraction(frame_rate))
    )


@pytest.mark.ffmpeg
@pytest.mark.parametrize("pixel_format", ["yuv420p", "yuv444p"])
@pytest.mark.parametrize("artifact_kind", ["raw", "processed"])
def test_materialize_video_hls_real_ffmpeg_commits_staged_output(
    hls_center: Center,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pixel_format: str,
    artifact_kind: str,
) -> None:
    from unittest.mock import patch

    monkeypatch.setattr(
        hls_media.ffmpeg_wrapper,
        "get_stream_info",
        transcode_execution.get_stream_info,
    )
    source_path = tmp_path / "hls-source.mp4"
    _write_tiny_ffmpeg_mp4(source_path, pixel_format=pixel_format)
    source_probe = hls_media.probe_video_artifact(source_path)
    assert source_probe.pixel_format == pixel_format
    create_video = (
        _create_raw_video if artifact_kind == "raw" else _create_processed_video
    )
    source_payload = source_path.read_bytes()
    video = create_video(
        center=hls_center,
        payload=source_payload,
    )

    with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as processes:
        result = hls_media.materialize_video_hls(video.pk, artifact_kind=artifact_kind)
    encoder_commands = [
        call.args[0]
        for call in processes.call_args_list
        if call.args[0][0] == resolve_ffmpeg_executable()
    ]
    assert len(encoder_commands) == 1
    assert encoder_commands[0][encoder_commands[0].index("-f") + 1] == "hls"

    artifact = VideoHlsArtifact.objects.get(video=video, artifact_kind=artifact_kind)
    assert artifact.status == VideoHlsArtifact.Status.READY.value
    assert result.status == "materialized"
    assert result.segment_count >= 1

    paths = EndoregPathsModel.from_environment()
    playlist_path = Path(paths.storage / result.playlist_relative_path)
    segment_dir = Path(paths.storage / result.segment_directory_relative_path)
    segments = sorted(segment_dir.glob("seg_*.ts"))

    assert playlist_path.is_file()
    playlist_text = playlist_path.read_text(encoding="utf-8")
    assert "#EXTM3U" in playlist_text
    assert "#EXT-X-KEY" in playlist_text
    key_uri = _extract_hls_key_uri(playlist_text)
    segment_uris = _playlist_segment_uris(playlist_text)
    assert key_uri == f"/endoreg-api/media/videos/{video.pk}/hls/key/{result.key_id}/"
    assert segment_uris
    for segment_uri in segment_uris:
        assert segment_uri.startswith(
            f"/endoreg-api/media/videos/{video.pk}/hls/segments/{result.key_id}/seg_"
        )
        assert segment_uri.endswith(".ts")
    for uri in [key_uri, *segment_uris]:
        _assert_api_rooted_relative_uri(uri)
    assert len(segments) == result.segment_count
    assert all(segment.is_file() and segment.stat().st_size > 0 for segment in segments)
    assert not (
        paths.transcoding / "hls_output" / str(video.pk) / result.key_id
    ).exists()
    assert not list(segment_dir.glob("*.key"))
    assert not hls_media._temporary_plaintext_source_dir(
        video_id=video.pk, key_id=artifact.key_id
    ).exists()
    video.refresh_from_db()
    field_file = video.raw_file if artifact_kind == "raw" else video.processed_file
    with field_file.open("rb") as retained_source:
        assert retained_source.read() == source_payload


@pytest.mark.ffmpeg
def test_online_rotation_regenerates_real_hls_content_keys_after_playback(
    hls_center: Center,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from endoreg_db.services.secret_rotation.storage import (
        StorageRotationReport,
        _rotate_hls,
    )
    from endoreg_db.services.media.operation_gate import (
        create_video_stream_lease,
        release_media_operation_lease,
    )
    from endoreg_db.utils.encryption.encryption import load_master_key
    from tests.services.test_secret_rotation import write_ring

    monkeypatch.setattr(
        hls_media.ffmpeg_wrapper, "get_stream_info", transcode_execution.get_stream_info
    )
    source_path = tmp_path / "rotation-source.mp4"
    _write_tiny_ffmpeg_mp4(source_path, pixel_format="yuv420p")
    video = _create_processed_video(center=hls_center, payload=source_path.read_bytes())
    first = hls_media.materialize_video_hls(video.pk)
    original = VideoHlsArtifact.objects.get(key_id=first.key_id)
    old_content_key = hls_media.unwrap_hls_content_key(original)
    ring = write_ring(tmp_path, b"n" * 32, (load_master_key(),))
    monkeypatch.setenv("LX_ANNOTATE_MASTER_KEYRING_FILE", str(ring))
    lease = create_video_stream_lease(video, file_type="processed", ttl_seconds=60)
    deferred = StorageRotationReport()
    _rotate_hls(deferred, apply=True)
    assert deferred.deferred == 1 and deferred.hls_regenerated == 0
    release_media_operation_lease(lease)
    completed = StorageRotationReport()
    _rotate_hls(completed, apply=True)
    assert completed.hls_regenerated == 1 and completed.failed == 0
    current = hls_media.get_ready_hls_artifact(video=video)
    assert current.key_id != original.key_id
    assert hls_media.hls_uses_active_master_key(current)
    assert hls_media.unwrap_hls_content_key(current) != old_content_key
    assert hls_media.unwrap_hls_content_key(original) == old_content_key


@pytest.mark.ffmpeg
def test_hls_rejects_unsupported_source_before_encoding(
    hls_center: Center,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch

    monkeypatch.setattr(
        hls_media.ffmpeg_wrapper, "get_stream_info", transcode_execution.get_stream_info
    )
    source_path = tmp_path / "oversized-source.mp4"
    _write_tiny_ffmpeg_mp4(source_path)
    video = _create_processed_video(center=hls_center, payload=source_path.read_bytes())
    monkeypatch.setenv("ENDOREG_VIDEO_STORAGE_MAX_WIDTH", "32")
    with (
        patch.object(subprocess, "Popen", wraps=subprocess.Popen) as processes,
        pytest.raises(VideoStorageNormalizationError, match="Source dimensions"),
    ):
        hls_media.materialize_video_hls(video.pk, artifact_kind="processed")
    assert all(
        call.args[0][0] != resolve_ffmpeg_executable()
        for call in processes.call_args_list
    )
    artifact = VideoHlsArtifact.objects.get(video=video, artifact_kind="processed")
    assert artifact.status == VideoHlsArtifact.Status.FAILED.value
    assert artifact.playlist_relative_path == ""
    assert not hls_media._temporary_plaintext_source_dir(
        video_id=video.pk, key_id=artifact.key_id
    ).exists()


@pytest.mark.ffmpeg
def test_materialize_video_hls_profile_failure_prevents_publication(
    hls_center: Center,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_path = tmp_path / "invalid-profile-source.mp4"
    _write_tiny_ffmpeg_mp4(source_path)
    video = _create_processed_video(
        center=hls_center,
        payload=source_path.read_bytes(),
    )

    def fail_profile_validation(**_kwargs: object) -> None:
        raise RuntimeError("generated HLS profile mismatch")

    monkeypatch.setattr(
        hls_media,
        "_validate_generated_hls_profile",
        fail_profile_validation,
    )

    with pytest.raises(RuntimeError, match="generated HLS profile mismatch"):
        hls_media.materialize_video_hls(video.pk, artifact_kind="processed")

    artifact = VideoHlsArtifact.objects.get(video=video, artifact_kind="processed")
    paths = EndoregPathsModel.from_environment()
    assert artifact.status == VideoHlsArtifact.Status.FAILED.value
    assert artifact.playlist_relative_path == ""
    assert artifact.segment_directory_relative_path == ""
    assert not (
        paths.transcoding / "hls_output" / str(video.pk) / str(artifact.key_id)
    ).exists()


def test_materialize_video_hls_encrypts_raw_for_local_authenticated_playback(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_raw_video(center=hls_center, payload=b"raw local playback")
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)

    result = hls_media.materialize_video_hls(video.pk, artifact_kind="raw")

    artifact = VideoHlsArtifact.objects.get(video=video, artifact_kind="raw")
    assert artifact.status == VideoHlsArtifact.Status.READY
    assert result.artifact_kind == "raw"
    assert Path(result.playlist_relative_path).parts[:3] == (
        "streamable_videos",
        "raw",
        "hls",
    )
    assert hls_media.unwrap_hls_content_key(artifact) != b"raw local playback"


def test_get_ready_hls_artifact_accepts_ready_raw_artifact(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_raw_video(center=hls_center, payload=b"ready raw")
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    hls_media.materialize_video_hls(video.pk, artifact_kind="raw")
    artifact = VideoHlsArtifact.objects.get(video=video, artifact_kind="raw")

    resolved = hls_media.get_ready_hls_artifact(
        video=video,
        key_id=artifact.key_id,
    )

    assert resolved.pk == artifact.pk


@pytest.mark.parametrize("artifact_kind", ["raw", "processed"])
@pytest.mark.parametrize("incompatibility", ["missing_hash", "unknown_profile"])
def test_incompatible_hls_is_regenerated_without_adoption(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
    artifact_kind: str,
    incompatibility: str,
) -> None:
    create_video = (
        _create_raw_video if artifact_kind == "raw" else _create_processed_video
    )
    video = create_video(center=hls_center)
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    hls_media.materialize_video_hls(video.pk, artifact_kind=artifact_kind)
    artifact = video.hls_artifacts.get(artifact_kind=artifact_kind)
    if incompatibility == "missing_hash":
        artifact.source_content_hash = ""
    else:
        artifact.encoding_profile_name = "unsupported"
    artifact.save()
    old_playlist = hls_media.hls_playlist_path(artifact)

    with pytest.raises(FileNotFoundError, match="source identity is stale"):
        hls_media.get_ready_hls_artifact(video=video, artifact_kind=artifact_kind)
    with pytest.raises(FileNotFoundError, match="source identity is stale"):
        hls_media.get_ready_hls_artifact(
            video=video,
            key_id=artifact.key_id,
        )
    assert old_playlist.is_file()
    result = hls_media.materialize_video_hls(video.pk, artifact_kind=artifact_kind)
    assert result.status == "materialized"
    replacement = hls_media.get_ready_hls_artifact(
        video=video, artifact_kind=artifact_kind
    )
    assert replacement.key_id != artifact.key_id
    assert replacement.source_content_hash
    assert len(fake_hls.source_payloads) == 2
    assert not old_playlist.exists()
    assert not video.hls_artifacts.filter(pk=artifact.pk).exists()
    with pytest.raises(VideoHlsArtifact.DoesNotExist):
        hls_media.get_ready_hls_artifact(video=video, key_id=artifact.key_id)


def test_stale_queued_output_is_never_restored_as_ready(
    hls_center: Center, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = _create_processed_video(center=hls_center)
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", FakeHlsOutputRecorder().run)
    hls_media.materialize_video_hls(video.pk)
    artifact = video.hls_artifacts.get()
    video.hls_artifacts.filter(pk=artifact.pk).update(
        status="queued",
        updated_at=hls_media.hls_materialization_stale_before() - timedelta(seconds=1),
    )
    reservation = hls_media.reserve_hls_materialization_dispatch(video_id=video.pk)
    artifact.refresh_from_db()
    assert artifact.status == "failed"
    assert artifact.error_code == "stale_attempt"
    assert reservation.artifact_id != artifact.pk
    assert not video.hls_artifacts.filter(status="ready").exists()


def test_video_hls_access_and_deletion_respect_scope_and_playback_lease(
    hls_center: Center, monkeypatch: pytest.MonkeyPatch
) -> None:
    from endoreg_db.exceptions import MediaOperationDeferred
    from endoreg_db.services.media.operation_gate import (
        create_video_stream_lease,
        release_media_operation_lease,
    )

    video = _create_raw_video(center=hls_center)
    other = _create_raw_video(center=hls_center, payload=b"other source")
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", FakeHlsOutputRecorder().run)
    hls_media.materialize_video_hls(video.pk, artifact_kind="raw")
    artifact = video.hls_artifacts.get()
    playlist = hls_media.hls_playlist_path(artifact)
    for owner, kind in ((other, "raw"), (video, "processed")):
        with pytest.raises(VideoHlsArtifact.DoesNotExist):
            hls_media.get_ready_hls_artifact(
                video=owner, artifact_kind=kind, key_id=artifact.key_id
            )
    lease = create_video_stream_lease(video, file_type="hls_raw_playlist")
    with pytest.raises(MediaOperationDeferred):
        hls_media.delete_video_hls_artifacts(video, artifact_kind="raw")
    assert playlist.is_file()
    assert video.hls_artifacts.filter(pk=artifact.pk).exists()
    release_media_operation_lease(lease)
    assert hls_media.delete_video_hls_artifacts(video, artifact_kind="raw")
    assert not playlist.exists()
    assert not video.hls_artifacts.exists()
    assert video.raw_file.name is not None
    assert video.raw_file.storage.exists(video.raw_file.name)
    assert not hls_media.delete_video_hls_artifacts(video, artifact_kind="raw")


@pytest.mark.parametrize(
    ("field", "value", "matches"),
    [
        ("encoding_profile_name", "clinical_h264_libx264_crf_v1", True),
        ("encoding_profile_name", "clinical_h264_nvenc_cq_v1", True),
        ("encoding_profile_name", "unsupported", False),
        ("source_content_hash", "", False),
        ("source_content_hash", "f" * 64, False),
        ("source_file_name", "other.mp4", False),
        ("artifact_kind", "unknown", False),
    ],
)
def test_source_match_predicates_share_identity_checks_without_metadata_reads(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: str,
    matches: bool,
) -> None:
    from unittest.mock import Mock

    video = _create_processed_video(center=hls_center)
    video.processed_video_hash = video.raw_video_hash
    video.save(update_fields=["processed_video_hash"])
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", FakeHlsOutputRecorder().run)
    result = hls_media.materialize_video_hls(video.pk)
    artifact = VideoHlsArtifact.objects.get(key_id=result.key_id)
    setattr(artifact, field, value)
    content_hash = Mock(wraps=hls_media._source_content_hash)
    monkeypatch.setattr(hls_media, "_source_content_hash", content_hash)

    assert (
        hls_media.hls_artifact_matches_current_source_metadata(
            video=video, artifact=artifact
        )
        is matches
    )
    content_hash.assert_not_called()
    assert (
        hls_media._ready_artifact_matches_current_source(video=video, artifact=artifact)
        is matches
    )


def test_hls_reuses_verified_hash_and_rejects_same_name_replacement(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import patch
    from endoreg_db.services.video_files import source_hash as video_source_hash

    video = _create_processed_video(center=hls_center, payload=b"original processed")
    video.processed_video_hash = hashlib.sha256(b"original processed").hexdigest()
    video.save(update_fields=["processed_video_hash"])
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    with patch.object(
        video_source_hash, "get_file_hash", wraps=video_source_hash.get_file_hash
    ) as read:
        hls_media.materialize_video_hls(video.pk, artifact_kind="processed")
        hls_media.get_ready_hls_artifact(video=video, artifact_kind="processed")
        hls_media.materialize_video_hls(video.pk, artifact_kind="processed")
        assert read.call_count == 1

        # Even a valid-looking persisted digest cannot authorize changed bytes.
        storage = video.processed_file.storage
        replacement = storage.save(
            "replacement.mp4", ContentFile(b"modified processed")
        )
        Path(video.processed_file.path).write_bytes(
            Path(storage.path(replacement)).read_bytes()
        )
        with pytest.raises(FileNotFoundError, match="source identity is stale"):
            hls_media.get_ready_hls_artifact(video=video, artifact_kind="processed")
        assert read.call_count == 2


def test_materialize_video_hls_failure_unlinks_partial_segments_and_keys(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    video = _create_processed_video(center=hls_center, payload=b"failing source")
    observed_temp_key_paths: list[Path] = []

    def fake_run_ffmpeg_hls(
        *,
        source: BinaryIO,
        source_file_name: str,
        source_size_bytes: int | None,
        temp_source_dir: Path,
        key_info_path: Path,
        segment_pattern: Path,
        playlist_path: Path,
        segment_base_url: str,
        encoding_profile: hls_media.HlsEncodingProfile,
    ) -> None:
        _ = source_file_name
        _ = source_size_bytes
        _ = temp_source_dir
        _ = source.read()
        _ = playlist_path
        _ = segment_base_url
        _ = encoding_profile
        key_info_lines = key_info_path.read_text(encoding="utf-8").splitlines()
        observed_temp_key_paths.append(Path(key_info_lines[1]))
        segment_pattern.parent.mkdir(parents=True, exist_ok=True)
        (segment_pattern.parent / "seg_000.ts").write_bytes(b"partial segment")
        raise RuntimeError("ffmpeg failed")

    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_run_ffmpeg_hls)

    with pytest.raises(RuntimeError, match="ffmpeg failed"):
        hls_media.materialize_video_hls(video.pk, artifact_kind="processed")

    artifact = VideoHlsArtifact.objects.get(video=video, artifact_kind="processed")
    assert artifact.status == VideoHlsArtifact.Status.FAILED.value
    assert artifact.error_code == VideoHlsArtifact.ErrorCode.MATERIALIZATION_FAILED
    assert artifact.key_ciphertext is None
    assert artifact.key_nonce is None
    assert artifact.playlist_relative_path == ""
    assert artifact.segment_directory_relative_path == ""
    assert all(not path.exists() for path in observed_temp_key_paths)

    paths = EndoregPathsModel.from_environment()
    failed_hls_dir = (
        paths.storage
        / "streamable_videos"
        / "processed"
        / "hls"
        / str(video.uuid)
        / str(artifact.key_id)
    )
    assert not failed_hls_dir.exists()
    temp_key_dir = (
        paths.transcoding / "hls_key_material" / str(video.pk) / str(artifact.key_id)
    )
    assert not temp_key_dir.exists()
    temp_output_dir = (
        paths.transcoding / "hls_output" / str(video.pk) / str(artifact.key_id)
    )
    assert not temp_output_dir.exists()


@pytest.mark.parametrize("error_type", [VideoStorageNormalizationError, ValueError])
def test_deterministic_hls_validation_failure_is_not_rematerialized_and_does_not_block(
    hls_center: Center,
    monkeypatch: pytest.MonkeyPatch,
    error_type: type[Exception],
) -> None:
    failed_video = _create_processed_video(
        center=hls_center,
        payload=b"deterministic validation failure",
    )
    subsequent_video = _create_processed_video(
        center=hls_center,
        payload=b"independent subsequent source",
    )
    calls = 0

    def fail_validation(**_kwargs: object) -> None:
        nonlocal calls
        calls += 1
        raise error_type("deterministic presentation-timestamp drift")

    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fail_validation)
    with pytest.raises(
        error_type,
        match="presentation-timestamp drift",
    ):
        hls_media.materialize_video_hls(
            failed_video.pk,
            artifact_kind="processed",
        )

    repeated = hls_media.materialize_video_hls(
        failed_video.pk,
        artifact_kind="processed",
    )
    assert repeated.status == "failed_validation"
    assert calls == 1

    failed_artifact = VideoHlsArtifact.objects.get(
        video=failed_video,
        artifact_kind=VideoHlsArtifact.ArtifactKind.PROCESSED.value,
    )
    assert failed_artifact.status == VideoHlsArtifact.Status.FAILED.value
    assert (
        failed_artifact.error_code == VideoHlsArtifact.ErrorCode.VALIDATION_FAILED.value
    )
    paths = EndoregPathsModel.from_environment()
    assert not (
        paths.transcoding
        / "hls_output"
        / str(failed_video.pk)
        / str(failed_artifact.key_id)
    ).exists()
    assert not VideoHlsArtifact.objects.filter(
        video=failed_video,
        status=VideoHlsArtifact.Status.READY.value,
    ).exists()
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    subsequent = hls_media.materialize_video_hls(
        subsequent_video.pk,
        artifact_kind="processed",
    )
    assert subsequent.status == "materialized"


def test_ffmpeg_hls_command_uses_explicit_nvenc_cq_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        hls_media.ffmpeg_wrapper,
        "resolve_ffmpeg_executable",
        lambda: "/usr/bin/ffmpeg",
    )
    profile = hls_encoding.hls_encoding_profile_by_name("clinical_h264_nvenc_cq_v1")
    command = cast(Any, hls_media)._ffmpeg_command(
        key_info_path=Path("/tmp/key_info.txt"),
        segment_pattern=Path("/tmp/seg_%03d.ts"),
        playlist_path=Path("/tmp/playlist.m3u8"),
        segment_base_url="/media/videos/1/hls/",
        encoding_profile=profile,
        input_arg="pipe:0",
    )
    assert command[command.index("-codec:v") + 1] == "h264_nvenc"
    assert command[command.index("-gpu") + 1] == "0"
    assert command[command.index("-rc:v") + 1] == "vbr"
    assert command[command.index("-cq:v") + 1] == "18"
    assert command[command.index("-b:v") + 1] == "0"
    assert "-crf" not in command
    assert "-threads" not in command


def test_nvenc_preflight_requires_one_isolated_visible_gpu(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(hls_encoding.CUDA_VISIBLE_DEVICES_ENV, raising=False)
    profile = hls_encoding.hls_encoding_profile_by_name("clinical_h264_nvenc_cq_v1")
    with pytest.raises(VideoStorageNormalizationError, match="exactly one GPU"):
        hls_encoding.assert_hls_encoder_runtime_available(
            ffmpeg_executable="/usr/bin/ffmpeg",
            profile=profile,
        )


def test_nvenc_preflight_uses_supported_frame_dimensions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured_command: list[str] = []

    def run_preflight(
        command: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        captured_command.extend(command)
        return subprocess.CompletedProcess(command, returncode=0, stdout="", stderr="")

    monkeypatch.setenv(hls_encoding.CUDA_VISIBLE_DEVICES_ENV, "0")
    monkeypatch.setattr(hls_encoding.subprocess, "run", run_preflight)
    profile = hls_encoding.hls_encoding_profile_by_name("clinical_h264_nvenc_cq_v1")

    hls_encoding.assert_hls_encoder_runtime_available(
        ffmpeg_executable="/usr/bin/ffmpeg",
        profile=profile,
    )

    assert (
        captured_command[captured_command.index("-i") + 1]
        == "color=c=black:s=256x256:r=1"
    )


def test_hls_key_cleanup_failure_blocks_new_attempt_until_reconciled(
    hls_center: Center, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = _create_processed_video(center=hls_center)
    fake_hls = FakeHlsOutputRecorder()
    monkeypatch.setattr(hls_media, "_run_ffmpeg_hls", fake_hls.run)
    unlink = hls_media.safe_unlink_file

    def fail_key_unlink(path: Path, *, missing_ok: bool = False) -> None:
        if path.name == "hls.key":
            raise OSError("HLS key cleanup denied")
        return unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(hls_media, "safe_unlink_file", fail_key_unlink)
    with pytest.raises(OSError, match="HLS key cleanup denied"):
        hls_media.materialize_video_hls(video.pk)
    failed = VideoHlsArtifact.objects.get(video=video, status="failed")
    key_dir = hls_media._temporary_key_dir(video_id=video.pk, key_id=failed.key_id)
    assert (key_dir / "hls.key").is_file()
    with pytest.raises(OSError, match="HLS key cleanup denied"):
        hls_media.materialize_video_hls(video.pk)
    assert len(fake_hls.source_payloads) == 1
    monkeypatch.setattr(hls_media, "safe_unlink_file", unlink)
    result = hls_media.materialize_video_hls(video.pk)
    assert result.status == "materialized"
    assert not key_dir.exists()
    assert len(fake_hls.source_payloads) == 2


@pytest.mark.parametrize(
    "status,error_code,iv_hex,valid",
    [
        ("ready", "", "a" * 32, True),
        ("failed", "materialization_failed", "", True),
        ("ready", "materialization_failed", "", False),
        ("failed", "", "", False),
        ("ready", "", "a" * 31, False),
        ("ready", "", "g" * 32, False),
    ],
)
def test_hls_model_rejects_invalid_failure_state_and_initialization_vector(
    status: str, error_code: str, iv_hex: str, valid: bool
) -> None:
    from django.core.exceptions import ValidationError

    artifact = VideoHlsArtifact(
        status=status,
        error_code=error_code,
        iv_hex=iv_hex,
        source_content_hash="a" * 64,
    )
    if valid:
        artifact.clean()
    else:
        with pytest.raises(ValidationError):
            artifact.clean()


def test_disappearing_source_settles_only_its_queued_attempt(
    hls_center: Center,
) -> None:
    from endoreg_db.tasks import video_hls_materialization

    video = _create_processed_video(center=hls_center)
    other = VideoFile.objects.create(center=hls_center, raw_video_hash="other")
    reservation = hls_media.reserve_hls_materialization_dispatch(video_id=video.pk)
    artifact = VideoHlsArtifact.objects.get(pk=reservation.artifact_id)
    VideoFile.objects.filter(pk=video.pk).update(processed_file="missing-private.mp4")
    key = str(reservation.attempt_key_id)
    for video_id, kind, token in (
        (other.pk, "processed", key),
        (video.pk, "raw", key),
        (video.pk, "processed", str(uuid4())),
    ):
        with pytest.raises(hls_media.HlsSourceMissing):
            hls_media.materialize_video_hls(
                video_id,
                artifact_kind=kind,
                reserved_artifact_id=artifact.pk,
                reservation_key_id=token,
            )
        artifact.refresh_from_db()
        assert artifact.status == VideoHlsArtifact.Status.QUEUED

    task = cast(Any, video_hls_materialization)
    with pytest.raises(RuntimeError, match="^missing_source$"):
        task.run(video.pk, "processed", False, artifact.pk, key)
    artifact.refresh_from_db()
    assert artifact.status == VideoHlsArtifact.Status.FAILED
    assert artifact.last_error == "inconsistent_artifact"
    assert (
        task.run(video.pk, "processed", False, artifact.pk, key)["status"]
        == "already_settled"
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.integration
@pytest.mark.expensive
@pytest.mark.ffmpeg
def test_lost_hls_dispatch_recovers_once_after_worker_kill(
    hls_center: Center,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Commit without publishing, race two sweepers, then kill the first encoder."""
    from concurrent.futures import ThreadPoolExecutor
    import os
    import shutil
    import signal
    import sys
    from threading import Barrier
    import time
    from celery import Celery
    from django.conf import settings
    from django.db import connections
    from endoreg_db.tasks import recover_stale_hls_dispatches_task

    redis_server = shutil.which("redis-server")
    if not redis_server or sys.platform != "linux":
        pytest.skip("requires a local Redis server and Linux prefork workers")

    schedule = settings.CELERY_BEAT_SCHEDULE["recover-stale-hls-dispatches"]
    assert schedule["options"]["queue"] == settings.CELERY_MAINTENANCE_QUEUE
    assert schedule["options"]["expires"] < schedule["schedule"]
    clip = tmp_path / "synthetic.mp4"
    _write_tiny_ffmpeg_mp4(clip)
    video = _create_processed_video(center=hls_center, payload=clip.read_bytes())
    original = hls_media.reserve_hls_materialization_dispatch(video_id=video.pk)
    attempts = VideoHlsArtifact.objects.filter(video=video)
    assert hls_media.recover_stale_hls_dispatches()["queued"] == 0
    attempts.update(updated_at=hls_media.hls_materialization_stale_before())

    with tempfile.TemporaryDirectory() as root:
        socket = Path(root) / "broker.sock"
        broker = f"redis+socket://{socket}"
        monkeypatch.setenv("CELERY_BROKER_URL", broker)
        barrier = Barrier(2, timeout=30)

        def sweep() -> int:
            try:
                with Celery("hls-recovery", broker=broker) as app:
                    assert (
                        not app.conf.task_always_eager and app.conf.broker_url == broker
                    )
                    barrier.wait()
                    return recover_stale_hls_dispatches_task.run()["queued"]
            finally:
                connections.close_all()

        server = subprocess.Popen(
            [
                redis_server,
                "--port",
                "0",
                "--unixsocket",
                str(socket),
                "--unixsocketperm",
                "700",
                "--dir",
                root,
                "--save",
                "",
                "--appendonly",
                "no",
            ],
            stdout=subprocess.DEVNULL,
        )
        try:
            deadline = time.monotonic() + 15
            while not socket.is_socket():
                assert server.poll() is None and time.monotonic() < deadline
                time.sleep(0.05)
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [pool.submit(sweep) for _ in range(2)]
                assert sorted(result.result(timeout=60) for result in results) == [0, 1]

            assert attempts.get(pk=original.artifact_id).error_code == "stale_attempt"
            replacement = attempts.get(status="queued")
            assert replacement.key_id != original.attempt_key_id
            database = settings.DATABASES["default"]
            repo = Path(__file__).resolve().parents[2]
            worker = subprocess.Popen(
                [
                    sys.executable,
                    str(repo / "tests/helpers/hls_worker.py"),
                    str(socket),
                    database["NAME"],
                    database["USER"],
                    str(database["PORT"]),
                    str(replacement.key_id),
                ],
                env={**os.environ, "PYTHONPATH": str(repo)},
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 150
                while not attempts.filter(pk=replacement.pk, status="ready").exists():
                    assert worker.poll() is None and time.monotonic() < deadline
                    time.sleep(0.25)
                assert Path(str(socket) + ".claimed").exists()
                assert Path(str(socket) + ".redelivered").exists()
                assert attempts.count() == 2
                assert (
                    hls_media.get_ready_hls_artifact(
                        video=video, artifact_kind="processed"
                    )
                    == replacement
                )
            finally:
                worker.terminate()
                try:
                    worker.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    os.killpg(worker.pid, signal.SIGKILL)
                    worker.wait(timeout=10)
        finally:
            server.terminate()
            server.wait(timeout=10)
