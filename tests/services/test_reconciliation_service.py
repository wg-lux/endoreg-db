# pyright: reportPrivateUsage=false
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace, TracebackType
from typing import Generic, TypeVar

import pytest
from _pytest.monkeypatch import MonkeyPatch

from endoreg_db.import_files.context.file_lock import STALE_LOCK_SECONDS
from endoreg_db.services.runtime.reconciliation import ReconciliationService
from endoreg_db.services.media.state import update_media_state
from tests.helpers.media_states import create_media_state

T = TypeVar("T")


class _FakeQuerySet(Generic[T]):
    def __init__(self, items: Sequence[T]) -> None:
        self._items = list(items)

    def filter(self, **kwargs: object) -> "_FakeQuerySet[T]":
        return self

    def exclude(self, **kwargs: object) -> list[T]:
        return list(self._items)

    def select_for_update(self) -> "_FakeQuerySet[T]":
        return self

    def get(self, *, pk: int) -> T:
        return next(item for item in self._items if getattr(item, "pk", None) == pk)


class _FakeManager(Generic[T]):
    def __init__(self, items: Sequence[T]) -> None:
        self._items = list(items)

    def select_related(self, *args: str, **kwargs: object) -> "_FakeManager[T]":
        return self

    def filter(self, **kwargs: object) -> list[T]:
        return list(self._items)


class _DummyRawFile:
    name: str
    storage: object | None

    def __init__(self, name: str, storage: object | None = None) -> None:
        self.name = name
        self.storage = storage


class _DummyVideo:
    pk: int
    raw_video_hash: str
    raw_file: _DummyRawFile
    suffix: str
    saved: list[tuple[str, ...]]

    def __init__(
        self, raw_video_hash: str, raw_file_name: str, suffix: str = ".mp4"
    ) -> None:
        self.raw_video_hash = raw_video_hash
        self.pk = id(self)
        self.raw_file = _DummyRawFile(raw_file_name)
        self.suffix = suffix
        self.saved = []

    def get_raw_file_path(self) -> None:
        return None

    def save(self, update_fields: Sequence[str] | None = None) -> None:
        if update_fields is None:
            self.saved.append(())
        else:
            self.saved.append(tuple(update_fields))


class _FakeAtomic:
    def __enter__(self) -> "_FakeAtomic":
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool:
        return False


@pytest.mark.unit
def test_reconciliation_retains_local_lock_files_regardless_of_age(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    import_video = tmp_path / "import_video"
    import_report = tmp_path / "import_report"
    import_video.mkdir(parents=True, exist_ok=True)
    import_report.mkdir(parents=True, exist_ok=True)

    stale_lock = import_video / "stale.mp4.lock"
    stale_lock.write_text("lock")
    old = time.time() - (STALE_LOCK_SECONDS + 10)
    os.utime(stale_lock, (old, old))

    fresh_lock = import_report / "fresh.pdf.lock"
    fresh_lock.write_text("lock")

    runtime_paths = reconciliation_module.get_runtime_paths()
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_paths",
        lambda: runtime_paths.model_copy(
            update={
                "import_video": import_video,
                "import_report": import_report,
            }
        ),
        raising=True,
    )

    removed = ReconciliationService().clear_stale_lock_files()

    assert removed == 0
    assert stale_lock.exists()
    assert fresh_lock.exists()


@pytest.mark.unit
def test_reconciliation_retains_artifacts_without_attempt_ownership(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    sensitive_dir = tmp_path / "sensitive_videos"
    anonym_dir = tmp_path / "processed_videos_final"
    temp_dir = tmp_path / "temp"
    for path in (sensitive_dir, anonym_dir, temp_dir):
        path.mkdir(parents=True, exist_ok=True)

    orphan_part = sensitive_dir / "abc.part.mp4"
    orphan_part.write_bytes(b"temp")
    orphan_uuid = temp_dir / f"{uuid.uuid4()}.mp4"
    orphan_uuid.write_bytes(b"temp")
    completed_part = anonym_dir / "donehash.part.mp4"
    completed_part.write_bytes(b"keep")
    old = time.time() - (STALE_LOCK_SECONDS + 10)
    for path in (orphan_part, orphan_uuid, completed_part):
        os.utime(path, (old, old))

    runtime_paths = reconciliation_module.get_runtime_paths()
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_paths",
        lambda: runtime_paths.model_copy(
            update={
                "sensitive_video": sensitive_dir,
                "anonym_video": anonym_dir,
                "transcoding": temp_dir,
            }
        ),
        raising=True,
    )
    removed = ReconciliationService().cleanup_orphaned_artifacts()

    assert removed == 0
    assert orphan_part.exists()
    assert orphan_uuid.exists()
    assert completed_part.exists()


@pytest.mark.unit
def test_cleanup_ignores_recent_part_files(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    sensitive_dir = tmp_path / "sensitive_videos"
    anonym_dir = tmp_path / "processed_videos_final"
    temp_dir = tmp_path / "temp"
    for path in (sensitive_dir, anonym_dir, temp_dir):
        path.mkdir(parents=True, exist_ok=True)

    recent_part = sensitive_dir / "recent.part.mp4"
    recent_part.write_bytes(b"fresh")

    runtime_paths = reconciliation_module.get_runtime_paths()
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_paths",
        lambda: runtime_paths.model_copy(
            update={
                "sensitive_video": sensitive_dir,
                "anonym_video": anonym_dir,
                "transcoding": temp_dir,
            }
        ),
        raising=True,
    )

    removed = ReconciliationService().cleanup_orphaned_artifacts()

    assert removed == 0
    assert recent_part.exists()


@pytest.mark.unit
def test_cleanup_retains_stale_part_files_without_attempt_ownership(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    sensitive_dir = tmp_path / "sensitive_videos"
    anonym_dir = tmp_path / "processed_videos_final"
    temp_dir = tmp_path / "temp"
    for path in (sensitive_dir, anonym_dir, temp_dir):
        path.mkdir(parents=True, exist_ok=True)

    stale_part = sensitive_dir / "stale.part.mp4"
    stale_part.write_bytes(b"stale")
    old = time.time() - (STALE_LOCK_SECONDS + 10)
    os.utime(stale_part, (old, old))

    runtime_paths = reconciliation_module.get_runtime_paths()
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_paths",
        lambda: runtime_paths.model_copy(
            update={
                "sensitive_video": sensitive_dir,
                "anonym_video": anonym_dir,
                "transcoding": temp_dir,
            }
        ),
        raising=True,
    )

    removed = ReconciliationService().cleanup_orphaned_artifacts()

    assert removed == 0
    assert stale_part.exists()


@pytest.mark.unit
def test_startup_reconciliation_delegates_recovery_to_media_integrity(
    monkeypatch: MonkeyPatch,
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    calls: list[str] = []

    def fake_clear_stale_lock_files(self: ReconciliationService) -> int:
        calls.append("locks")
        return 0

    def fake_relink_broken_video_raw_files(self: ReconciliationService) -> int:
        calls.append("raw")
        return 0

    def fake_cleanup_orphaned_artifacts(self: ReconciliationService) -> int:
        calls.append("cleanup")
        return 0

    def fake_reset_incomplete_processing_states(self: ReconciliationService) -> int:
        calls.append("states")
        return 0

    def fake_reconcile_media_integrity() -> None:
        calls.append("media_integrity")

    monkeypatch.setattr(
        ReconciliationService,
        "clear_stale_lock_files",
        fake_clear_stale_lock_files,
    )
    monkeypatch.setattr(
        ReconciliationService,
        "relink_broken_video_raw_files",
        fake_relink_broken_video_raw_files,
    )
    monkeypatch.setattr(
        ReconciliationService,
        "cleanup_orphaned_artifacts",
        fake_cleanup_orphaned_artifacts,
    )
    monkeypatch.setattr(
        ReconciliationService,
        "reset_incomplete_processing_states",
        fake_reset_incomplete_processing_states,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "reconcile_media_integrity",
        fake_reconcile_media_integrity,
        raising=True,
    )

    ReconciliationService().run()

    assert calls == ["locks", "raw", "cleanup", "states", "media_integrity"]


@pytest.mark.unit
def test_reconciliation_relinks_broken_raw_file_to_canonical_name(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    storage_dir = tmp_path / "storage"
    sensitive_dir = storage_dir / "sensitive_videos"
    sensitive_dir.mkdir(parents=True, exist_ok=True)

    legacy_path = sensitive_dir / "legacy_name.mp4"
    legacy_path.write_bytes(b"legacy-video")

    saved: list[tuple[str, ...]] = []

    class DummyVideo(_DummyVideo):
        def __init__(self) -> None:
            super().__init__(
                raw_video_hash="abc123",
                raw_file_name="sensitive_videos/legacy_name.mp4",
            )

        def save(self, update_fields: Sequence[str] | None = None) -> None:
            if update_fields is None:
                saved.append(())
            else:
                saved.append(tuple(update_fields))

    video = DummyVideo()

    class FakeQuerySet(_FakeQuerySet[DummyVideo]):
        def __init__(self) -> None:
            super().__init__([video])

    @contextmanager
    def fake_atomic() -> Generator[None, None, None]:
        yield

    runtime_paths = reconciliation_module.get_runtime_paths()
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_paths",
        lambda: runtime_paths.model_copy(
            update={
                "storage": storage_dir,
                "sensitive_video": sensitive_dir,
            }
        ),
        raising=True,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "VideoFile",
        SimpleNamespace(objects=FakeQuerySet()),
        raising=True,
    )

    def fake_sha256_file(_path: Path) -> str:
        return "no-match"

    monkeypatch.setattr(
        reconciliation_module,
        "get_file_hash",
        fake_sha256_file,
        raising=True,
    )
    monkeypatch.setattr(
        reconciliation_module.transaction,
        "atomic",
        fake_atomic,
        raising=True,
    )

    recovered = ReconciliationService().relink_broken_video_raw_files()

    canonical_path = sensitive_dir / "abc123.mp4"
    assert recovered == 1
    assert canonical_path.exists()
    assert not legacy_path.exists()
    assert video.raw_file.name == "sensitive_videos/abc123.mp4"
    assert saved == [("raw_file",)]


@pytest.mark.unit
def test_reconciliation_relinks_by_content_hash_for_legacy_overwrite(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    storage_dir = tmp_path / "storage"
    sensitive_dir = storage_dir / "sensitive_videos"
    sensitive_dir.mkdir(parents=True, exist_ok=True)

    recovered_source = sensitive_dir / "old_import_name.mp4"
    recovered_source.write_bytes(b"legacy-original-bytes")

    class DummyVideo(_DummyVideo):
        def __init__(self) -> None:
            super().__init__(
                raw_video_hash="expected-hash",
                raw_file_name="sensitive_videos/missing.mp4",
            )

        def save(self, update_fields: Sequence[str] | None = None) -> None:
            if update_fields is None:
                self.saved.append(())
            else:
                self.saved.append(tuple(update_fields))

    video = DummyVideo()

    class FakeQuerySet(_FakeQuerySet[DummyVideo]):
        def __init__(self) -> None:
            super().__init__([video])

    @contextmanager
    def fake_atomic() -> Generator[None, None, None]:
        yield

    runtime_paths = reconciliation_module.get_runtime_paths()
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_paths",
        lambda: runtime_paths.model_copy(
            update={
                "storage": storage_dir,
                "sensitive_video": sensitive_dir,
            }
        ),
        raising=True,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "VideoFile",
        SimpleNamespace(objects=FakeQuerySet()),
        raising=True,
    )

    def fake_sha256_file(path: Path) -> str:
        return "expected-hash" if path == recovered_source else "other"

    monkeypatch.setattr(
        reconciliation_module,
        "get_file_hash",
        fake_sha256_file,
        raising=True,
    )
    monkeypatch.setattr(
        reconciliation_module.transaction,
        "atomic",
        fake_atomic,
        raising=True,
    )

    recovered = ReconciliationService().relink_broken_video_raw_files()

    canonical_path = sensitive_dir / "expected-hash.mp4"
    assert recovered == 1
    assert canonical_path.exists()
    assert not recovered_source.exists()
    assert video.raw_file.name == "sensitive_videos/expected-hash.mp4"


@pytest.mark.unit
def test_reconciliation_skips_relink_when_multiple_content_hash_candidates(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    storage_dir = tmp_path / "storage"
    sensitive_dir = storage_dir / "sensitive_videos"
    sensitive_dir.mkdir(parents=True, exist_ok=True)

    first = sensitive_dir / "first.mp4"
    second = sensitive_dir / "second.mp4"
    first.write_bytes(b"a")
    second.write_bytes(b"b")

    class DummyVideo(_DummyVideo):
        def __init__(self) -> None:
            super().__init__(
                raw_video_hash="dupe-hash",
                raw_file_name="sensitive_videos/missing.mp4",
            )

    video = DummyVideo()

    class FakeQuerySet(_FakeQuerySet[DummyVideo]):
        def __init__(self) -> None:
            super().__init__([video])

    runtime_paths = reconciliation_module.get_runtime_paths()
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_paths",
        lambda: runtime_paths.model_copy(
            update={
                "storage": storage_dir,
                "sensitive_video": sensitive_dir,
            }
        ),
        raising=True,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "VideoFile",
        SimpleNamespace(objects=FakeQuerySet()),
        raising=True,
    )

    def fake_sha256_file(_path: Path) -> str:
        return "dupe-hash"

    monkeypatch.setattr(
        reconciliation_module,
        "get_file_hash",
        fake_sha256_file,
        raising=True,
    )

    recovered = ReconciliationService().relink_broken_video_raw_files()

    assert recovered == 0
    assert first.exists()
    assert second.exists()
    assert video.raw_file.name == "sensitive_videos/missing.mp4"


@pytest.mark.unit
def test_relink_skips_if_canonical_taken(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    storage_dir = tmp_path / "storage"
    sensitive_dir = storage_dir / "sensitive_videos"
    sensitive_dir.mkdir(parents=True, exist_ok=True)

    canonical_path = sensitive_dir / "abc.mp4"
    canonical_path.write_bytes(b"existing")
    lost_path = sensitive_dir / "lost_video.mp4"
    lost_path.write_bytes(b"recover-me")

    class DummyVideo(_DummyVideo):
        def __init__(self) -> None:
            super().__init__(
                raw_video_hash="abc", raw_file_name="sensitive_videos/missing.mp4"
            )

    video = DummyVideo()

    class FakeQuerySet(_FakeQuerySet[DummyVideo]):
        def __init__(self) -> None:
            super().__init__([video])

    runtime_paths = reconciliation_module.get_runtime_paths()
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_paths",
        lambda: runtime_paths.model_copy(
            update={
                "storage": storage_dir,
                "sensitive_video": sensitive_dir,
            }
        ),
        raising=True,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "VideoFile",
        SimpleNamespace(objects=FakeQuerySet()),
        raising=True,
    )

    def fake_sha256_file(path: Path) -> str:
        return "abc" if path == lost_path else "other"

    monkeypatch.setattr(
        reconciliation_module,
        "get_file_hash",
        fake_sha256_file,
        raising=True,
    )

    recovered = ReconciliationService().relink_broken_video_raw_files()

    assert recovered == 0
    assert canonical_path.exists()
    assert lost_path.exists()
    assert video.raw_file.name == "sensitive_videos/missing.mp4"


@pytest.mark.unit
def test_relink_first_winner_for_duplicate_hash(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    storage_dir = tmp_path / "storage"
    sensitive_dir = storage_dir / "sensitive_videos"
    sensitive_dir.mkdir(parents=True, exist_ok=True)

    legacy_path = sensitive_dir / "legacy.mp4"
    legacy_path.write_bytes(b"recover")

    class DummyVideo(_DummyVideo):
        def __init__(self, label: str) -> None:
            super().__init__(
                raw_video_hash="xyz",
                raw_file_name=f"sensitive_videos/{label}.mp4",
            )

    first_video = DummyVideo("missing_a")
    second_video = DummyVideo("missing_b")

    class FakeQuerySet(_FakeQuerySet[DummyVideo]):
        def __init__(self) -> None:
            super().__init__([first_video, second_video])

    @contextmanager
    def fake_atomic() -> Generator[None, None, None]:
        yield

    runtime_paths = reconciliation_module.get_runtime_paths()
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_paths",
        lambda: runtime_paths.model_copy(
            update={
                "storage": storage_dir,
                "sensitive_video": sensitive_dir,
            }
        ),
        raising=True,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "VideoFile",
        SimpleNamespace(objects=FakeQuerySet()),
        raising=True,
    )

    def fake_sha256_file(path: Path) -> str:
        return "xyz" if path == legacy_path else "other"

    monkeypatch.setattr(
        reconciliation_module,
        "get_file_hash",
        fake_sha256_file,
        raising=True,
    )
    monkeypatch.setattr(
        reconciliation_module.transaction,
        "atomic",
        fake_atomic,
        raising=True,
    )

    recovered = ReconciliationService().relink_broken_video_raw_files()

    canonical_path = sensitive_dir / "xyz.mp4"
    assert recovered == 1
    assert canonical_path.exists()
    assert first_video.raw_file.name == "sensitive_videos/xyz.mp4"
    assert second_video.raw_file.name == "sensitive_videos/missing_b.mp4"


@pytest.mark.unit
def test_recovery_after_partial_success_updates_db_to_existing_canonical_path(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    storage_dir = tmp_path / "storage"
    sensitive_dir = storage_dir / "sensitive_videos"
    sensitive_dir.mkdir(parents=True, exist_ok=True)

    canonical_path = sensitive_dir / "crash-hash.mp4"
    canonical_path.write_bytes(b"canonical")

    class DummyVideo(_DummyVideo):
        def __init__(self) -> None:
            super().__init__(
                raw_video_hash="crash-hash",
                raw_file_name="pending/old.mp4",
            )

    video = DummyVideo()

    class FakeQuerySet(_FakeQuerySet[DummyVideo]):
        def __init__(self) -> None:
            super().__init__([video])

    @contextmanager
    def fake_atomic() -> Generator[None, None, None]:
        yield

    runtime_paths = reconciliation_module.get_runtime_paths()
    monkeypatch.setattr(
        reconciliation_module,
        "get_runtime_paths",
        lambda: runtime_paths.model_copy(
            update={
                "storage": storage_dir,
                "sensitive_video": sensitive_dir,
            }
        ),
        raising=True,
    )
    monkeypatch.setattr(
        reconciliation_module,
        "VideoFile",
        SimpleNamespace(objects=FakeQuerySet()),
        raising=True,
    )
    monkeypatch.setattr(
        reconciliation_module.transaction,
        "atomic",
        fake_atomic,
        raising=True,
    )

    recovered = ReconciliationService().relink_broken_video_raw_files()

    assert recovered == 1
    assert canonical_path.exists()
    assert video.raw_file.name == "sensitive_videos/crash-hash.mp4"
    assert video.saved == [("raw_file",)]


@pytest.mark.unit
def test_build_content_hash_index_skips_part_named_candidates_and_hash_errors(
    monkeypatch: MonkeyPatch, tmp_path: Path
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    sensitive_dir = tmp_path / "sensitive_videos"
    sensitive_dir.mkdir(parents=True, exist_ok=True)

    good = sensitive_dir / "good.mp4"
    good.write_bytes(b"good")
    skipped_part = sensitive_dir / "ghost.part.mp4"
    skipped_part.write_bytes(b"part")
    bad = sensitive_dir / "bad.mp4"
    bad.write_bytes(b"bad")

    def fake_hash(path: Path) -> str:
        if path == bad:
            raise OSError("broken link")
        if path == good:
            return "target"
        return "other"

    monkeypatch.setattr(reconciliation_module, "get_file_hash", fake_hash, raising=True)

    matches = ReconciliationService()._build_content_hash_index(
        sensitive_dir=sensitive_dir,
        target_hashes={"target"},
    )

    assert matches == {"target": [good]}


@pytest.mark.django_db
def test_reconciliation_retains_incomplete_states_without_generation_link(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from endoreg_db.models.state.video import VideoState
    from endoreg_db.models.state.raw_pdf import RawPdfState

    video = create_media_state(VideoState, processing_started=True, was_created=False)
    report = create_media_state(RawPdfState, processing_started=True)
    failed_report = create_media_state(
        RawPdfState, processing_error=True, processing_started=True
    )
    before = (list(VideoState.objects.values()), list(RawPdfState.objects.values()))
    assert ReconciliationService().reset_incomplete_processing_states() == 0
    assert before == (
        list(VideoState.objects.values()),
        list(RawPdfState.objects.values()),
    )
    assert f"state_id={video.pk} status=started" in caplog.text
    assert f"state_id={report.pk} status=processing_anonymization" in caplog.text
    assert f"state_id={failed_report.pk} status=failed" not in caplog.text


@pytest.mark.django_db
@pytest.mark.parametrize(
    "change", ["already_validated", "validated_during_scan", "source_changed"]
)
def test_reconciliation_does_not_resurrect_validated_raw_media(
    monkeypatch: MonkeyPatch, tmp_path: Path, change: str
) -> None:
    from endoreg_db.models import Center, VideoFile
    import endoreg_db.services.runtime.reconciliation as module

    video = VideoFile.objects.create(
        center=Center.objects.create(name=f"reconciliation-{uuid.uuid4().hex}"),
        raw_video_hash=uuid.uuid4().hex,
        raw_file="sensitive_videos/retired.mp4",
        processed_file="processed_videos_final/accepted.mp4",
    )
    state = video.get_or_create_state()
    update_media_state(
        state, changes={"anonymization_validated": change == "already_validated"}
    )
    original_reference = video.raw_file.name

    def scan(
        self: ReconciliationService, *, sensitive_dir: Path, target_hashes: set[str]
    ) -> dict[str, list[Path]]:
        assert change != "already_validated"
        if change == "source_changed":
            VideoFile.objects.filter(pk=video.pk).update(
                raw_file="sensitive_videos/new-source.mp4"
            )
        else:
            update_media_state(state, changes={"anonymization_validated": True})
        return {}

    def forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("Validated raw media must not be restored or streamed")

    def missing_file(field_file: object) -> bool:
        return False

    def candidate(*args: object, **kwargs: object) -> Path:
        return tmp_path / "old-intake.mp4"

    monkeypatch.setattr(module, "file_exists", missing_file)
    monkeypatch.setattr(ReconciliationService, "_build_content_hash_index", scan)
    monkeypatch.setattr(
        ReconciliationService,
        "_resolve_video_raw_candidate",
        candidate,
    )
    monkeypatch.setattr(
        ReconciliationService, "_promote_video_raw_candidate", forbidden
    )
    monkeypatch.setattr(module, "sync_video_streamable_artifacts", forbidden)

    assert ReconciliationService().relink_broken_video_raw_files() == 0
    video.refresh_from_db()
    state.refresh_from_db()
    assert video.raw_file.name == (
        "sensitive_videos/new-source.mp4"
        if change == "source_changed"
        else original_reference
    )
    assert video.processed_file.name == "processed_videos_final/accepted.mp4"
    assert state.anonymization_validated == (change != "source_changed")


def test_should_run_startup_reconciliation_skips_pytest_entrypoints(
    monkeypatch: MonkeyPatch,
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    assert (
        reconciliation_module.should_run_startup_reconciliation(
            ["/venv/bin/pytest", "-q"]
        )
        is False
    )
    assert (
        reconciliation_module.should_run_startup_reconciliation(
            ["/venv/bin/py.test", "-q"]
        )
        is False
    )


def test_should_run_startup_reconciliation_only_allows_runtime_commands(
    monkeypatch: MonkeyPatch,
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    assert (
        reconciliation_module.should_run_startup_reconciliation(
            ["/venv/bin/python", "runserver"]
        )
        is True
    )
    assert (
        reconciliation_module.should_run_startup_reconciliation(
            ["/venv/bin/python", "load_base_db_data"]
        )
        is False
    )
    assert (
        reconciliation_module.should_run_startup_reconciliation(
            ["/venv/bin/python", "migrate"]
        )
        is False
    )


def test_startup_reconciliation_uses_executable_basename_and_pytest_presence(
    monkeypatch: MonkeyPatch,
) -> None:
    import endoreg_db.services.runtime.reconciliation as reconciliation_module

    argv = ["/venv/pytest-directory/bin/python", "runserver"]
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert reconciliation_module.should_run_startup_reconciliation(argv) is True
    assert reconciliation_module.should_run_startup_reconciliation(argv[:1]) is False
    assert (
        reconciliation_module.should_run_startup_reconciliation(
            ["/venv/bin/custom-pytest", "runserver"]
        )
        is False
    )
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "")
    assert reconciliation_module.should_run_startup_reconciliation(argv) is False


@pytest.mark.no_db
def test_startup_retries_after_process_death(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    from endoreg_db.services.runtime import reconciliation

    monkeypatch.setattr(reconciliation, "_reconciliation_ran", False)
    monkeypatch.setenv("ENDOREG_DISABLE_RECONCILIATION", "0")
    lock = tmp_path / "startup.lock"
    attempts: list[int] = []

    class StartupPass(ReconciliationService):
        lock_filename = str(lock)

        def run(self) -> None:
            attempts.append(1)
            if len(attempts) == 1:
                raise TimeoutError("repair timed out")

    service = StartupPass()
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            """
import fcntl, sys
with open(sys.argv[1], "w") as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    print("locked", flush=True)
    sys.stdin.read()
""",
            str(lock),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        try:
            assert holder.stdout and holder.stdout.readline() == "locked\n"
            service.run_once()
            assert not attempts
        finally:
            holder.kill()
    assert lock.exists()
    with pytest.raises(TimeoutError, match="repair timed out"):
        service.run_once()
    service.run_once()
    service.run_once()
    assert len(attempts) == 2
