from __future__ import annotations

from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.schemas.frame_annotation_export import (
    FRAME_ANNOTATION_EXPORT_MANIFEST_NAME,
    FrameAnnotationExportManifest,
)
from endoreg_db.schemas.video_storage import FramePresentationTimestamp
from endoreg_db.services.datasets import export_video_verification as service
from endoreg_db.utils.hashs import get_file_hash

MASTER = b"processed master"


def _write_manifest(tmp_path: Path, *, exported: bool) -> Path:
    reference = tmp_path / "reference.bin"
    reference.write_bytes(MASTER)
    manifest = FrameAnnotationExportManifest.model_validate(
        {
            "annotation_file_name": "annotations.json",
            "videos": [
                {
                    "video_id": 60,
                    "video_file_name": "video.mp4",
                    "video_file_name_source": "raw_video_hash",
                    "video_file_exported": exported,
                    "artifact_sha256": get_file_hash(reference),
                    "stream_time_base_num": 1,
                    "stream_time_base_den": 90_000,
                    "recording_timestamp_identity": "identical_ticks",
                    "recording_started_at": None,
                    "recording_ended_at": None,
                }
            ],
            "segments": [],
        }
    )
    path = tmp_path / FRAME_ANNOTATION_EXPORT_MANIFEST_NAME
    path.write_text(manifest.model_dump_json())
    return path


def _exported_flag(manifest_path: Path) -> bool:
    [video] = service.load_export_manifest(manifest_path).videos
    return video.video_file_exported


@pytest.fixture
def current_generation(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """The manifest's generation is current; copies write the verified master."""
    copies: list[Path] = []

    def generation(_entry: object) -> VideoFile:
        return cast(VideoFile, SimpleNamespace(pk=60))

    def accept(_video: object) -> None:
        return None

    def copy_master(_video: object, *, destination: Path) -> bool:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(MASTER)
        copies.append(destination)
        return True

    def no_comparison(
        _candidate: Path, _entry: object, _video: object
    ) -> tuple[None, str]:
        return None, "timeline not compared"

    monkeypatch.setattr(service, "_current_generation", generation)
    monkeypatch.setattr(service, "assert_video_media_export_ready", accept)
    monkeypatch.setattr(service, "copy_verified_processed_video", copy_master)
    monkeypatch.setattr(service, "_compare", no_comparison)
    return copies


def test_matching_video_is_verified_and_recorded(
    tmp_path: Path, current_generation: list[Path]
) -> None:
    manifest = _write_manifest(tmp_path, exported=False)
    (tmp_path / "videos").mkdir()
    (tmp_path / "videos" / "video.mp4").write_bytes(MASTER)

    [check] = service.verify_export_videos(manifest)

    assert check.status == "verified"
    assert current_generation == []
    assert _exported_flag(manifest) is True


def test_mismatching_video_is_kept_aside_and_replaced(
    tmp_path: Path, current_generation: list[Path]
) -> None:
    manifest = _write_manifest(tmp_path, exported=True)
    (tmp_path / "videos").mkdir()
    (tmp_path / "videos" / "video.mp4").write_bytes(b"re-encoded 59.94 fps copy")

    [check] = service.verify_export_videos(manifest)

    assert check.status == "repaired"
    assert (tmp_path / "videos" / "video.mp4").read_bytes() == MASTER
    quarantined = tmp_path / "videos" / "unverified" / "video.mp4"
    assert check.quarantined_to == quarantined
    assert quarantined.read_bytes() == b"re-encoded 59.94 fps copy"
    assert _exported_flag(manifest) is True


@pytest.mark.usefixtures("current_generation")
def test_unverified_master_keeps_candidate_quarantined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _write_manifest(tmp_path, exported=True)
    candidate = tmp_path / "videos" / "video.mp4"
    candidate.parent.mkdir()
    candidate.write_bytes(b"re-encoded copy")

    def unverified(_video: object, *, destination: Path) -> bool:
        return False

    monkeypatch.setattr(service, "copy_verified_processed_video", unverified)
    [check] = service.verify_export_videos(manifest)

    assert check.status == "mismatch"
    assert check.quarantined_to is not None
    assert check.quarantined_to.read_bytes() == b"re-encoded copy"
    assert not candidate.exists()
    assert _exported_flag(manifest) is False


def test_failed_repair_restores_candidate_and_allows_retry(
    tmp_path: Path, current_generation: list[Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _write_manifest(tmp_path, exported=True)
    before = manifest.read_bytes()
    candidate = tmp_path / "videos" / "video.mp4"
    candidate.parent.mkdir()
    candidate.write_bytes(b"re-encoded copy")

    def fail_copy(_video: object, *, destination: Path) -> bool:
        assert not destination.exists()
        raise OSError("master unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(service, "copy_verified_processed_video", fail_copy)
        with pytest.raises(OSError, match="master unavailable"):
            service.verify_export_videos(manifest)

    assert manifest.read_bytes() == before
    assert candidate.read_bytes() == b"re-encoded copy"
    assert not (candidate.parent / "unverified" / candidate.name).exists()
    [check] = service.verify_export_videos(manifest)
    assert check.status == "repaired"
    assert current_generation == [candidate]
    assert candidate.read_bytes() == MASTER


def test_annotation_only_export_is_completed_eagerly(
    tmp_path: Path, current_generation: list[Path]
) -> None:
    manifest = _write_manifest(tmp_path, exported=False)

    [check] = service.verify_export_videos(manifest)

    assert check.status == "repaired"
    assert current_generation == [tmp_path / "videos" / "video.mp4"]
    assert _exported_flag(manifest) is True


def test_external_candidate_is_never_moved(
    tmp_path: Path, current_generation: list[Path]
) -> None:
    manifest = _write_manifest(tmp_path, exported=False)
    backup = tmp_path / "backup" / "other-name.mp4"
    backup.parent.mkdir()
    backup.write_bytes(b"re-encoded copy")

    [check] = service.verify_export_videos(manifest, candidates={60: backup})

    assert check.status == "repaired"
    assert check.quarantined_to is None
    assert backup.read_bytes() == b"re-encoded copy"
    assert (tmp_path / "videos" / "video.mp4").read_bytes() == MASTER


def test_check_only_changes_nothing(
    tmp_path: Path, current_generation: list[Path]
) -> None:
    manifest = _write_manifest(tmp_path, exported=True)
    (tmp_path / "videos").mkdir()
    candidate = tmp_path / "videos" / "video.mp4"
    candidate.write_bytes(b"re-encoded copy")
    before = manifest.read_bytes()

    [check] = service.verify_export_videos(manifest, repair=False)

    assert check.status == "mismatch"
    assert candidate.read_bytes() == b"re-encoded copy"
    assert current_generation == []
    assert manifest.read_bytes() == before


def test_superseded_generation_is_reported_not_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = _write_manifest(tmp_path, exported=True)
    (tmp_path / "videos").mkdir()
    candidate = tmp_path / "videos" / "video.mp4"
    candidate.write_bytes(b"re-encoded copy")

    def no_generation(_entry: object) -> None:
        return None

    monkeypatch.setattr(service, "_current_generation", no_generation)

    [check] = service.verify_export_videos(manifest)

    assert check.status == "mismatch"
    assert "different generation" in check.detail
    assert candidate.read_bytes() == b"re-encoded copy"
    assert _exported_flag(manifest) is False


def test_unknown_candidate_video_is_rejected(tmp_path: Path) -> None:
    manifest = _write_manifest(tmp_path, exported=False)

    with pytest.raises(ValueError, match=r"\[61\]"):
        service.verify_export_videos(manifest, candidates={61: tmp_path / "x.mp4"})


def test_timeline_comparison_quantifies_a_re_timed_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """gc-10 video 60: a 1/60000 CFR copy against variable 1/90000 ticks."""
    candidate_ticks = [0, 1001, 2002, 3003]
    persisted_ticks: list[int | None] = [0, 1503, 3032, 4532]

    def probe(
        _path: Path, *, check_artifact: object
    ) -> tuple[SimpleNamespace, list[FramePresentationTimestamp]]:
        artifact = SimpleNamespace(
            timeline=SimpleNamespace(time_base_num=1, time_base_den=60_000)
        )
        frames = [
            FramePresentationTimestamp(
                presentation_timestamp=tick,
                presentation_time_seconds=tick / 60_000,
            )
            for tick in candidate_ticks
        ]
        return artifact, frames

    monkeypatch.setattr(service, "probe_local_mp4", probe)

    comparison = service.compare_candidate_timeline(
        tmp_path / "copy.mp4",
        persisted_timestamps=persisted_ticks,
        expected_time_base=Fraction(1, 90_000),
    )

    assert comparison.candidate_time_base == Fraction(1, 60_000)
    assert comparison.differing_frames == 3
    # Largest at frame 2: 3032/90000 s - 2002/60000 s ≈ 0.32 ms.
    assert comparison.max_abs_difference_seconds == float(
        Fraction(3032, 90_000) - Fraction(2002, 60_000)
    )


def test_timeline_comparison_accepts_identical_instants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(
        _path: Path, *, check_artifact: object
    ) -> tuple[SimpleNamespace, list[FramePresentationTimestamp]]:
        artifact = SimpleNamespace(
            timeline=SimpleNamespace(time_base_num=1, time_base_den=180_000)
        )
        frames = [
            FramePresentationTimestamp(
                presentation_timestamp=tick, presentation_time_seconds=tick / 180_000
            )
            for tick in (0, 3006, 6064)
        ]
        return artifact, frames

    monkeypatch.setattr(service, "probe_local_mp4", probe)

    comparison = service.compare_candidate_timeline(
        tmp_path / "copy.mp4",
        persisted_timestamps=[0, 1503, 3032],
        expected_time_base=Fraction(1, 90_000),
    )

    assert comparison.differing_frames == 0
    assert comparison.max_abs_difference_seconds == 0
