from importlib import import_module
from pathlib import Path
from collections.abc import Iterable
from dataclasses import dataclass
import hashlib

import pytest

sm = import_module("endoreg_db.services.streaming.streamable_media")
from endoreg_db.utils.storage_profile import PayloadKind, StoragePolicy
from endoreg_db.utils.paths import get_runtime_paths


class DummyStorageMode:
    STREAMABLE = "fs_encrypted_streamable"
    ENCRYPTED = "app_encrypted"


@dataclass(frozen=True)
class DummyFieldFile:
    name: str


@dataclass(frozen=True)
class StreamableRoots:
    root: Path
    raw_root: Path
    processed_root: Path


class DummyVideo:
    StorageMode = DummyStorageMode

    def __init__(self) -> None:
        self.raw_payload = b"\x00\x00\x00\x20ftypmp42raw-source"
        self.processed_payload = b"\x00\x00\x00\x20ftypmp42processed-source"
        self.raw_streamable_payload = b"\x00\x00\x00\x20ftypmp42moovmdatraw"
        self.processed_streamable_payload = b"\x00\x00\x00\x20ftypmp42moovmdatprocessed"
        self.pk = 1
        self.raw_video_hash = hashlib.sha256(self.raw_payload).hexdigest()
        self.processed_video_hash = hashlib.sha256(self.processed_payload).hexdigest()
        self.raw_file = DummyFieldFile("raw/input.mp4")
        self.processed_file = DummyFieldFile("processed/input.mp4")
        self.raw_streamable_relative_path = ""
        self.processed_streamable_relative_path = ""
        self.storage_mode = DummyStorageMode.ENCRYPTED
        self.saved_update_fields: list[str] = []

    def save(self, update_fields: Iterable[str] = ()) -> None:
        self.saved_update_fields = list(update_fields or [])


def _fs_streamable_policy(kind: PayloadKind) -> StoragePolicy:
    return StoragePolicy.FS_STREAMABLE


def _app_encrypted_policy(kind: PayloadKind) -> StoragePolicy:
    return StoragePolicy.APP_ENCRYPTED


@pytest.fixture
def video() -> DummyVideo:
    return DummyVideo()


@pytest.fixture
def streamable_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> StreamableRoots:
    raw_root = get_runtime_paths().streamable_videos_raw_media
    processed_root = get_runtime_paths().streamable_videos_processed_media

    return StreamableRoots(
        root=tmp_path,
        raw_root=raw_root,
        processed_root=processed_root,
    )


def test_streamable_media_state_centralizes_artifact_decisions(
    video: DummyVideo,
    streamable_roots: StreamableRoots,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def policy(kind: PayloadKind) -> StoragePolicy:
        if kind == PayloadKind.VIDEO_RAW:
            return StoragePolicy.FS_STREAMABLE
        return StoragePolicy.APP_ENCRYPTED

    video.processed_streamable_relative_path = (
        f"streamable_videos/processed/{video.processed_video_hash}.mp4"
    )
    monkeypatch.setattr(sm, "resolve_storage_policy", policy)

    state = sm.resolve_streamable_media_state(
        video,
        include_raw=True,
        include_processed=True,
    )
    decisions = {decision.spec.kind: decision for decision in state.artifacts}

    raw_decision = decisions[sm.StreamableArtifactKind.RAW]
    processed_decision = decisions[sm.StreamableArtifactKind.PROCESSED]

    assert raw_decision.disposition == sm.StreamableArtifactDisposition.SYNC
    assert raw_decision.target_path == streamable_roots.raw_root / (
        f"{video.raw_video_hash}.mp4"
    )
    assert (
        processed_decision.disposition
        == sm.StreamableArtifactDisposition.CLEAR_STALE_PATH
    )
    assert processed_decision.target_path is None


@pytest.mark.parametrize(
    ("include_raw", "named_source"), [(False, True), (True, False)]
)
def test_streamable_media_state_resolves_targets_only_for_included_named_sources(
    video: DummyVideo,
    monkeypatch: pytest.MonkeyPatch,
    include_raw: bool,
    named_source: bool,
) -> None:
    if not named_source:
        video.raw_file = DummyFieldFile("")
    video.raw_streamable_relative_path = "streamable_videos/raw/legacy.mp4"
    monkeypatch.setattr(sm, "resolve_storage_policy", _fs_streamable_policy)

    def unexpected_target(*_args: object, **_kwargs: object) -> Path:
        raise AssertionError("Ignored derivative resolved a target")

    monkeypatch.setattr(sm, "_video_streamable_target", unexpected_target)

    state = sm.resolve_streamable_media_state(
        video, include_raw=include_raw, include_processed=False
    )

    assert all(
        decision.disposition == sm.StreamableArtifactDisposition.IGNORE
        and decision.target_path is None
        for decision in state.artifacts
    )


def test_sync_does_not_materialize_plaintext_raw_or_set_streamable_mode(
    video: DummyVideo,
    streamable_roots: StreamableRoots,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sm,
        "resolve_storage_policy",
        _fs_streamable_policy,
    )

    update_fields = sm.sync_video_streamable_artifacts(
        video,
        include_raw=True,
        include_processed=False,
        save=True,
    )

    target = streamable_roots.raw_root / f"{video.raw_video_hash}.mp4"

    assert not target.exists()
    assert video.raw_streamable_relative_path == ""
    assert video.storage_mode == DummyStorageMode.ENCRYPTED
    assert update_fields == []
    assert video.saved_update_fields == []


def test_sync_is_idempotent_and_does_not_rewrite_existing_plaintext(
    video: DummyVideo,
    streamable_roots: StreamableRoots,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sm,
        "resolve_storage_policy",
        _fs_streamable_policy,
    )

    target = streamable_roots.raw_root / f"{video.raw_video_hash}.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(video.raw_streamable_payload)
    video.raw_streamable_relative_path = (
        f"streamable_videos/raw/{video.raw_video_hash}.mp4"
    )
    video.storage_mode = DummyStorageMode.STREAMABLE

    update_fields = sm.sync_video_streamable_artifacts(
        video,
        include_raw=True,
        include_processed=False,
        save=True,
    )

    assert not target.exists()
    assert video.raw_streamable_relative_path == ""
    assert video.storage_mode == DummyStorageMode.ENCRYPTED
    assert update_fields == ["raw_streamable_relative_path", "storage_mode"]


def test_sync_force_removes_existing_plaintext(
    video: DummyVideo,
    streamable_roots: StreamableRoots,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sm,
        "resolve_storage_policy",
        _fs_streamable_policy,
    )

    target = streamable_roots.raw_root / f"{video.raw_video_hash}.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(video.raw_streamable_payload)

    video.raw_streamable_relative_path = (
        f"streamable_videos/raw/{video.raw_video_hash}.mp4"
    )
    video.storage_mode = DummyStorageMode.STREAMABLE

    update_fields = sm.sync_video_streamable_artifacts(
        video,
        include_raw=True,
        include_processed=False,
        save=True,
        force=True,
    )

    assert not target.exists()
    assert video.raw_streamable_relative_path == ""
    assert video.storage_mode == DummyStorageMode.ENCRYPTED
    assert update_fields == ["raw_streamable_relative_path", "storage_mode"]


def test_sync_does_not_adopt_untracked_existing_plaintext(
    video: DummyVideo,
    streamable_roots: StreamableRoots,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sm,
        "resolve_storage_policy",
        _fs_streamable_policy,
    )

    target = streamable_roots.raw_root / f"{video.raw_video_hash}.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(video.raw_streamable_payload)

    video.raw_streamable_relative_path = ""

    update_fields = sm.sync_video_streamable_artifacts(
        video,
        include_raw=True,
        include_processed=False,
        save=True,
    )

    assert video.raw_streamable_relative_path == ""
    assert target.exists()
    assert update_fields == []


def test_sync_removes_existing_plaintext_with_wrong_hash(
    video: DummyVideo,
    streamable_roots: StreamableRoots,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sm,
        "resolve_storage_policy",
        _fs_streamable_policy,
    )

    target = streamable_roots.raw_root / f"{video.raw_video_hash}.mp4"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\x00\x00\x00\x20ftypmp42mdatwrongmoov")
    video.raw_streamable_relative_path = (
        f"streamable_videos/raw/{video.raw_video_hash}.mp4"
    )
    video.storage_mode = DummyStorageMode.STREAMABLE

    update_fields = sm.sync_video_streamable_artifacts(
        video,
        include_raw=True,
        include_processed=False,
        save=True,
    )

    assert not target.exists()
    assert video.raw_streamable_relative_path == ""
    assert video.storage_mode == DummyStorageMode.ENCRYPTED
    assert update_fields == ["raw_streamable_relative_path", "storage_mode"]


def test_dry_run_does_not_write_file_or_set_streamable_mode(
    video: DummyVideo,
    streamable_roots: StreamableRoots,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sm,
        "resolve_storage_policy",
        _fs_streamable_policy,
    )

    update_fields = sm.sync_video_streamable_artifacts(
        video,
        include_raw=True,
        include_processed=False,
        save=False,
    )

    target = streamable_roots.raw_root / f"{video.raw_video_hash}.mp4"

    assert not target.exists()
    assert video.saved_update_fields == []
    assert video.storage_mode == DummyStorageMode.ENCRYPTED
    assert "storage_mode" not in update_fields


def test_skipped_policy_clears_stale_streamable_paths_and_app_encrypted_mode(
    video: DummyVideo,
    streamable_roots: StreamableRoots,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sm,
        "resolve_storage_policy",
        _app_encrypted_policy,
    )

    video.raw_streamable_relative_path = (
        f"streamable_videos/raw/{video.raw_video_hash}.mp4"
    )
    video.processed_streamable_relative_path = (
        f"streamable_videos/processed/{video.processed_video_hash}.mp4"
    )
    video.storage_mode = DummyStorageMode.STREAMABLE

    update_fields = sm.sync_video_streamable_artifacts(
        video,
        include_raw=True,
        include_processed=True,
        save=True,
    )

    assert video.raw_streamable_relative_path == ""
    assert video.processed_streamable_relative_path == ""
    assert video.storage_mode == DummyStorageMode.ENCRYPTED
    assert "raw_streamable_relative_path" in update_fields
    assert "processed_streamable_relative_path" in update_fields
    assert "storage_mode" in update_fields
