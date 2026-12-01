from __future__ import annotations

# pyright: reportUnknownMemberType=false, reportUnknownArgumentType=false, reportPrivateUsage=false

"""
Unit tests for video import service functionality.

Tests the import_and_anonymize service function that combines VideoFile creation
with frame-level anonymization.
"""

import logging
import os
import shutil
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn, Protocol

import pytest
from endoreg_db.services.imports.execution import ImportExecutionFence


def _test_fence() -> ImportExecutionFence:
    return ImportExecutionFence("a" * 32, lambda: None, nullcontext)


from django.test import TestCase
from django.test.utils import override_settings

from endoreg_db.exceptions import InsufficientStorageError
from endoreg_db.import_files.context import ImportContext
from endoreg_db.models import Center, VideoFile
from endoreg_db.schemas.video_storage import (
    VideoArtifactProbe,
    VideoStorageNormalizationEvidence,
    VideoTimelineContract,
)
from endoreg_db.import_files.video_import_service import (
    VideoImportService,
)
from endoreg_db.import_files.video_import_service import local_raw_source_context

from endoreg_db.utils.file_operations import get_file_hash

from ..helpers.default_objects import get_default_center, get_default_processor
from ..media.video.helper import get_random_video_path_by_examination_alias
from tests.helpers.canonical_timestamps import normalization_evidence_fixture

# Environment-based test control
SKIP_EXPENSIVE_TESTS = os.environ.get("SKIP_EXPENSIVE_TESTS", "true").lower() == "true"

logger = logging.getLogger(__name__)
vis = VideoImportService()
from functools import partial

import_and_anonymize = partial(
    vis.import_and_anonymize_fenced, execution_fence=_test_fence()
)


class _VideoImportResultLike(Protocol):
    pk: int


class _VideoImportStateLike(Protocol):
    anonymization_validated: bool


class _VideoImportVideoLike(_VideoImportResultLike, Protocol):
    raw_video_hash: str
    state: _VideoImportStateLike


def _noop_validate_directories() -> None:
    return None


def _required_context_path(path: Path | None) -> Path:
    assert path is not None
    return path


def _normalization_evidence() -> VideoStorageNormalizationEvidence:
    timeline = VideoTimelineContract(
        fps_num=25,
        fps_den=1,
        duration_seconds=10.0,
        frame_count=250,
    )
    probe = VideoArtifactProbe(
        codec_name="h264",
        pixel_format="yuv420p",
        width=1920,
        height=1080,
        bit_rate_bps=800_000,
        size_bytes=1_000_000,
        timeline=timeline,
    )
    return VideoStorageNormalizationEvidence(
        profile_name="test",
        normalized_at=datetime.now(UTC),
        source=probe,
        output=probe,
        temporal_equivalent=True,
        storage_compliant=True,
    )


@pytest.fixture
def normalized_dummy_video(monkeypatch: pytest.MonkeyPatch) -> None:
    """Model the encoder boundary only for orchestration tests using fake bytes."""
    import endoreg_db.import_files.video_import_service as vis_module

    def normalize(
        *, input_path: Path, reference_path: Path, **_kwargs: object
    ) -> VideoStorageNormalizationEvidence:
        return normalization_evidence_fixture(reference_path, input_path)

    monkeypatch.setattr(vis_module, "normalize_video_file", normalize)


@pytest.fixture
def unit_import_checkpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bypass persisted checkpoints for orchestration tests using duck-typed videos."""
    import endoreg_db.import_files.video_import_service as vis_module

    def prepare_unit(
        ctx: ImportContext, prepare: Callable[[ImportContext], ImportContext]
    ) -> nullcontext[ImportContext]:
        return nullcontext(prepare(ctx))

    def clear_unit(_ctx: ImportContext) -> None:
        pass

    def no_pending_checkpoint(_instance: object) -> bool:
        return False

    monkeypatch.setattr(vis_module, "prepared_import_artifact", prepare_unit)
    monkeypatch.setattr(vis_module, "clear_import_checkpoint", clear_unit)
    monkeypatch.setattr(
        vis_module, "has_pending_import_checkpoint", no_pending_checkpoint
    )


def _no_existing_completed_video(
    self: VideoImportService,
    ctx: ImportContext,
) -> VideoFile | None:
    return None


def _noop_pipeline_storage_budget(
    self: VideoImportService,
    path: Path,
) -> None:
    return None


def _completed_video_file(
    *,
    file_hash: str,
    original_file_name: str = "completed-duplicate.mp4",
) -> VideoFile:
    return VideoFile(
        id=1,
        center=Center(name="university_hospital_wuerzburg"),
        raw_video_hash=file_hash,
        original_file_name=original_file_name,
        raw_file="raw/completed-source.mp4",
    )


def _path_provider(path: Path) -> Callable[[], Path]:
    def provide_path() -> Path:
        return path

    return provide_path


def _fail_success_finalize(ctx: ImportContext) -> NoReturn:
    raise AssertionError("failed anonymization must not finalize success")


def _fail_reanonymize_finalize_failure(ctx: ImportContext) -> NoReturn:
    raise AssertionError("successful re-anonymization should not finalize failure")


def _get_dummy_video_state(video: _VideoImportVideoLike) -> _VideoImportStateLike:
    return video.state


def _allow_staging_cleanup_roots(
    monkeypatch: pytest.MonkeyPatch,
    *roots: Path,
) -> None:
    import endoreg_db.import_files.file_storage.cleanup as cleanup_module

    monkeypatch.setattr(
        cleanup_module,
        "staging_cleanup_roots",
        lambda: tuple(roots),
        raising=True,
    )


# --- Centralized Lock Helpers ---


@contextmanager
def noop_file_lock(
    name: Path | str, lock_root: Path | None = None
) -> Generator[None, None, None]:
    yield


@contextmanager
def noop_hash_lock(
    file_hash: str, lock_root: Path | None = None
) -> Generator[None, None, None]:
    yield


def make_fake_file_lock(
    events: list[tuple[object, ...]] | None = None,
    enter_event: str = "file_lock",
    exit_event: str | None = None,
):
    @contextmanager
    def _lock(
        name: Path | str, lock_root: Path | None = None
    ) -> Generator[None, None, None]:
        if events is not None:
            events.append((enter_event, Path(name)))
        yield
        if events is not None and exit_event is not None:
            events.append((exit_event, Path(name)))

    return _lock


def make_fake_hash_lock(
    events: list[tuple[object, ...]] | None = None,
    enter_event: str = "hash_lock",
    exit_event: str | None = None,
    include_lock_root: bool = False,
    thread_lock: Any = None,
):
    @contextmanager
    def _lock(
        file_hash: str, lock_root: Path | None = None
    ) -> Generator[None, None, None]:
        def _record_enter():
            if events is not None:
                if include_lock_root and lock_root is not None:
                    events.append((enter_event, file_hash, Path(lock_root)))
                else:
                    events.append((enter_event, file_hash))

        def _record_exit():
            if events is not None and exit_event is not None:
                if include_lock_root and lock_root is not None:
                    events.append((exit_event, file_hash, Path(lock_root)))
                else:
                    events.append((exit_event, file_hash))

        if thread_lock is not None:
            with thread_lock:
                _record_enter()
                yield
                _record_exit()
        else:
            _record_enter()
            yield
            _record_exit()

    return _lock


@pytest.fixture(autouse=True)
def _isolate_duplicate_hls_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep import-service units from invoking the real HLS/database boundary."""
    import endoreg_db.import_files.file_storage.state_management as state_management
    import endoreg_db.import_files.video_import_service as vis_module

    def hls_ready(
        _video: VideoFile,
        *,
        force: bool = False,
        execution_guard: Callable[[], None] | None = None,
    ) -> None:
        del force
        if execution_guard is not None:
            execution_guard()

    for module in (state_management, vis_module):
        monkeypatch.setattr(
            module,
            "ensure_video_hls",
            hls_ready,
            raising=True,
        )


class TestVideoImportService(TestCase):
    """Test cases for video import service."""

    @classmethod
    def setUpClass(cls):
        """Set up session-scoped fixtures."""
        super().setUpClass()
        from endoreg_db.helpers.data_load_orchestrator import load_base_db_data

        load_base_db_data()

    def setUp(self):
        """Set up test fixtures."""
        super().setUp()
        self.center = get_default_center()
        self.processor = get_default_processor()

    @pytest.mark.integration
    def test_import_and_anonymize_success(self):
        if SKIP_EXPENSIVE_TESTS:
            self.skipTest(
                "Skipping expensive video import test (SKIP_EXPENSIVE_TESTS=true)"
            )

        filepath = get_random_video_path_by_examination_alias()

        vis_instance = VideoImportService()
        video_file = vis_instance.import_and_anonymize_fenced(
            file_path=filepath,
            center_name=self.center.name,
            processor_name=self.processor.name,
            execution_fence=_test_fence(),
        )

        assert isinstance(video_file, VideoFile)
        self.assertIsNotNone(video_file, "VideoFile should be created")
        self.assertIsInstance(video_file, VideoFile)
        self.assertEqual(video_file.center, self.center)
        self.assertEqual(video_file.processor, self.processor)

        if hasattr(video_file, "state") and video_file.state:
            self.assertIsNotNone(video_file.state)

    @pytest.mark.unit
    def test_import_and_anonymize_nonexistent_file(self):
        nonexistent_path = Path("/tmp/nonexistent_video.mp4")

        with self.assertRaises(FileNotFoundError):
            import_and_anonymize(
                file_path=nonexistent_path,
                center_name="university_hospital_wuerzburg",
                processor_name="olympus_cv_1500",
            )


@pytest.mark.unit
def test_import_and_anonymize_locks_original_before_sensitive_copy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    normalized_dummy_video: None,
    unit_import_checkpoints: None,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    monkeypatch.setattr(vis_module, "get_or_create_video_state", _get_dummy_video_state)

    source_path = tmp_path / "import" / "watcher.mp4"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"video")

    events: list[tuple[object, ...]] = []
    sensitive_path = tmp_path / "managed" / "sensitive_videos" / source_path.name

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )

    fake_file_lock = make_fake_file_lock(
        events, enter_event="lock_enter", exit_event="lock_exit"
    )

    def fake_create_sensitive_copy(
        src: Path,
        sensitive_root: Path,
        ctx: ImportContext,
    ) -> Path:
        events.append(("create_sensitive_copy", Path(src)))
        sensitive_path.parent.mkdir(parents=True, exist_ok=True)
        sensitive_path.write_bytes(src.read_bytes())
        return sensitive_path

    class DummyVideo:
        processed_file = None

        def __init__(self):
            self.pk = 1
            self.state = SimpleNamespace(anonymization_validated=False)
            self.raw_video_hash = "video-hash"
            self.sensitive_meta = object()

        def get_or_create_state(self) -> SimpleNamespace:
            return self.state

        def get_raw_file_path(self) -> Path:
            return sensitive_path

    def fake_create_or_retrieve(ctx: ImportContext) -> tuple[DummyVideo, bool, bool]:
        events.append(
            (
                "create_or_retrieve",
                Path(ctx.file_path),
                Path(ctx.sensitive_path) if ctx.sensitive_path else None,
            )
        )
        return DummyVideo(), False, True

    def fake_mark_instance_processing_started(
        instance: _VideoImportResultLike,
        ctx: ImportContext,
    ) -> None:
        events.append(("mark_processing_started", instance.pk))

    def fake_finalize_video_success(ctx: ImportContext) -> None:
        events.append(
            ("finalize_video_success", _required_context_path(ctx.anonymized_path))
        )

    class DummyAnonymizer:
        def anonymize_video(self, ctx: ImportContext) -> ImportContext:
            events.append(
                (
                    "anonymize_video",
                    Path(ctx.file_path),
                    _required_context_path(ctx.sensitive_path),
                )
            )
            ctx.anonymized_path = (
                tmp_path / "managed" / "anonymized_videos" / "video-hash.mp4"
            )
            ctx.anonymized_path.parent.mkdir(parents=True, exist_ok=True)
            ctx.anonymized_path.write_bytes(b"anon")
            return ctx

    monkeypatch.setattr(vis_module, "file_lock", fake_file_lock, raising=True)
    monkeypatch.setattr(vis_module, "content_hash_lock", noop_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module, "create_sensitive_copy", fake_create_sensitive_copy, raising=True
    )
    monkeypatch.setattr(
        vis_module,
        "create_or_retrieve_video_file",
        fake_create_or_retrieve,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "mark_instance_processing_started",
        fake_mark_instance_processing_started,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module, "finalize_video_success", fake_finalize_video_success, raising=True
    )

    service = VideoImportService()
    service.anonymizer = DummyAnonymizer()

    result = service.import_and_anonymize_fenced(
        file_path=source_path,
        center_name="university_hospital_wuerzburg",
        processor_name="olympus_cv_1500",
        execution_fence=_test_fence(),
    )

    assert result is not None
    assert result.pk == 1
    assert events[0] == ("lock_enter", source_path)
    assert events[1] == ("create_sensitive_copy", source_path)
    assert events[2] == ("create_or_retrieve", source_path, sensitive_path)
    assert ("anonymize_video", source_path, sensitive_path) in events


@pytest.mark.unit
def test_import_and_anonymize_anonymizer_failure_finalizes_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    unit_import_checkpoints: None,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    source_path = tmp_path / "import" / "watcher.mp4"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"video")

    events: list[tuple[object, ...]] = []
    sensitive_path = tmp_path / "managed" / "sensitive_videos" / source_path.name

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(
        VideoImportService,
        "_get_existing_completed_video",
        _no_existing_completed_video,
        raising=True,
    )
    monkeypatch.setattr(
        VideoImportService,
        "_ensure_pipeline_storage_budget",
        _noop_pipeline_storage_budget,
        raising=True,
    )

    def fake_create_sensitive_copy(
        src: Path,
        sensitive_root: Path,
        ctx: ImportContext,
    ) -> Path:
        events.append(("create_sensitive_copy", Path(src)))
        sensitive_path.parent.mkdir(parents=True, exist_ok=True)
        sensitive_path.write_bytes(src.read_bytes())
        return sensitive_path

    class DummyVideo:
        processed_file = None

        def __init__(self):
            self.pk = 1
            self.state = SimpleNamespace(anonymization_validated=False)
            self.raw_video_hash = "video-hash"
            self.sensitive_meta = object()
            self.original_file_name = source_path.name

        def get_or_create_state(self) -> SimpleNamespace:
            return self.state

        def get_raw_file_path(self) -> Path:
            return sensitive_path

    def fake_create_or_retrieve(ctx: ImportContext) -> tuple[DummyVideo, bool, bool]:
        events.append(
            (
                "create_or_retrieve",
                Path(ctx.file_path),
                Path(ctx.sensitive_path) if ctx.sensitive_path else None,
            )
        )
        return DummyVideo(), False, True

    class DummyAnonymizer:
        def anonymize_video(self, ctx: ImportContext) -> ImportContext:
            events.append(("anonymize_video", Path(ctx.file_path)))
            raise ValueError("anonymizer failed")

    monkeypatch.setattr(
        vis_module, "file_lock", make_fake_file_lock(events), raising=True
    )
    monkeypatch.setattr(vis_module, "content_hash_lock", noop_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module, "create_sensitive_copy", fake_create_sensitive_copy, raising=True
    )
    monkeypatch.setattr(
        vis_module,
        "create_or_retrieve_video_file",
        fake_create_or_retrieve,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "get_or_create_video_state",
        _get_dummy_video_state,
        raising=True,
    )

    def fake_mark_instance_processing_started(
        instance: _VideoImportResultLike,
        ctx: ImportContext,
    ) -> None:
        events.append(("mark_processing_started", instance.pk))

    def fake_finalize_failure(ctx: ImportContext, **kwargs: Any) -> None:
        assert ctx.current_video is not None
        events.append(("finalize_failure", ctx.current_video.pk))

    monkeypatch.setattr(
        vis_module,
        "mark_instance_processing_started",
        fake_mark_instance_processing_started,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "finalize_video_success",
        _fail_success_finalize,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "finalize_failure",
        fake_finalize_failure,
        raising=True,
    )

    service = VideoImportService(anonymizer=DummyAnonymizer())

    with pytest.raises(ValueError, match="anonymizer failed"):
        service.import_and_anonymize_fenced(
            file_path=source_path,
            center_name="university_hospital_wuerzburg",
            processor_name="olympus_cv_1500",
            execution_fence=_test_fence(),
        )

    assert ("anonymize_video", source_path) in events
    assert ("finalize_failure", 1) in events
    assert not any(event[0] == "finalize_video_success" for event in events)


@pytest.mark.unit
def test_import_and_anonymize_metadata_persistence_failure_finalizes_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    unit_import_checkpoints: None,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    source_path = tmp_path / "import" / "watcher-metadata-error.mp4"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"video")

    events: list[tuple[object, ...]] = []
    sensitive_path = tmp_path / "managed" / "sensitive_videos" / source_path.name

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(
        VideoImportService,
        "_get_existing_completed_video",
        _no_existing_completed_video,
        raising=True,
    )
    monkeypatch.setattr(
        VideoImportService,
        "_ensure_pipeline_storage_budget",
        _noop_pipeline_storage_budget,
        raising=True,
    )

    def fake_create_sensitive_copy(
        src: Path,
        sensitive_root: Path,
        ctx: ImportContext,
    ) -> Path:
        events.append(("create_sensitive_copy", Path(src)))
        sensitive_path.parent.mkdir(parents=True, exist_ok=True)
        sensitive_path.write_bytes(src.read_bytes())
        return sensitive_path

    class DummyVideo:
        processed_file = None

        def __init__(self):
            self.pk = 1
            self.state = SimpleNamespace(anonymization_validated=False)
            self.raw_video_hash = "video-hash"
            self.sensitive_meta = object()
            self.original_file_name = source_path.name

        def get_or_create_state(self) -> SimpleNamespace:
            return self.state

        def get_raw_file_path(self) -> Path:
            return sensitive_path

    def fake_create_or_retrieve(ctx: ImportContext) -> tuple[DummyVideo, bool, bool]:
        events.append(
            (
                "create_or_retrieve",
                Path(ctx.file_path),
                Path(ctx.sensitive_path) if ctx.sensitive_path else None,
            )
        )
        return DummyVideo(), False, True

    class DummyAnonymizer:
        def anonymize_video(self, ctx: ImportContext) -> ImportContext:
            events.append(("anonymize_video", Path(ctx.file_path)))
            raise RuntimeError("failed to persist extracted sensitive metadata")

    monkeypatch.setattr(
        vis_module, "file_lock", make_fake_file_lock(events), raising=True
    )
    monkeypatch.setattr(vis_module, "content_hash_lock", noop_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module,
        "create_sensitive_copy",
        fake_create_sensitive_copy,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "create_or_retrieve_video_file",
        fake_create_or_retrieve,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "get_or_create_video_state",
        _get_dummy_video_state,
        raising=True,
    )

    def fake_mark_instance_processing_started(
        instance: _VideoImportResultLike,
        ctx: ImportContext,
    ) -> None:
        events.append(("mark_processing_started", instance.pk))

    def fake_finalize_failure(ctx: ImportContext, **kwargs: Any) -> None:
        assert ctx.current_video is not None
        events.append(("finalize_failure", ctx.current_video.pk))

    monkeypatch.setattr(
        vis_module,
        "mark_instance_processing_started",
        fake_mark_instance_processing_started,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "finalize_video_success",
        _fail_success_finalize,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "finalize_failure",
        fake_finalize_failure,
        raising=True,
    )

    service = VideoImportService(anonymizer=DummyAnonymizer())

    with pytest.raises(
        RuntimeError, match="failed to persist extracted sensitive metadata"
    ):
        service.import_and_anonymize_fenced(
            file_path=source_path,
            center_name="university_hospital_wuerzburg",
            processor_name="olympus_cv_1500",
            execution_fence=_test_fence(),
        )

    assert ("anonymize_video", source_path) in events
    assert ("finalize_failure", 1) in events
    assert not any(event[0] == "finalize_video_success" for event in events)


@pytest.mark.unit
def test_superseded_attempt_cannot_finalize_video_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    source_path = tmp_path / "source.mp4"
    source_path.write_bytes(b"video")
    cleanup_called = False

    class LeaseLostForTest(RuntimeError):
        pass

    def reject_stale_worker() -> NoReturn:
        raise LeaseLostForTest("fenced")

    def forbidden_cleanup(ctx: ImportContext) -> None:
        nonlocal cleanup_called
        cleanup_called = True

    ctx = ImportContext(
        file_path=source_path,
        center_name="center",
        processor_name="processor",
        file_type="video",
        execution_guard=reject_stale_worker,
    )
    monkeypatch.setattr(
        vis_module,
        "finalize_failure",
        forbidden_cleanup,
        raising=True,
    )

    with pytest.raises(LeaseLostForTest, match="fenced"):
        vis_module._finalize_video_failure_if_owned(ctx)

    assert not cleanup_called


@pytest.mark.unit
def test_video_import_service_does_not_construct_anonymizer_in_init(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )

    def fail_anonymizer_init() -> None:
        raise AssertionError(
            "VideoAnonymizer should not be constructed during service init"
        )

    monkeypatch.setattr(
        vis_module, "VideoAnonymizer", fail_anonymizer_init, raising=True
    )

    service = VideoImportService()

    assert service._anonymizer is None


@pytest.mark.unit
def test_import_and_anonymize_uses_verified_local_raw_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    normalized_dummy_video: None,
    unit_import_checkpoints: None,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    source_path = tmp_path / "upload.mp4"
    source_path.write_bytes(b"uploaded-source")
    sensitive_path = tmp_path / "sensitive.mp4"
    sensitive_path.write_bytes(b"sensitive-source")
    raw_materialized = tmp_path / "raw-materialized.mp4"
    raw_materialized.write_bytes(b"canonical-raw-source")
    events: list[tuple[object, ...]] = []

    class DummyVideo:
        processed_file = None
        raw_video_hash = "dummy-video-hash"
        width = 640
        height = 480
        fps = 25.0
        duration = 1.0
        frame_count = 25
        state = object()
        sensitive_meta = None

        @contextmanager
        def ensure_local_raw_file(self):
            events.append(("ensure_enter", raw_materialized))
            yield raw_materialized
            events.append(("ensure_exit", raw_materialized))

    dummy_video = DummyVideo()

    class DummyAnonymizer:
        def anonymize_video(self, ctx: ImportContext) -> ImportContext:
            events.append(
                ("anonymize_path", _required_context_path(ctx.local_source_path))
            )
            events.append(("validated_hash", ctx.validated_raw_source_sha256))
            events.append(
                ("validated_width", ctx.validated_raw_source_stream.get("width"))
            )
            ctx.anonymized_path = tmp_path / "anonymized.mp4"
            ctx.anonymized_path.write_bytes(b"anonymized")
            return ctx

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(
        vis_module, "file_lock", make_fake_file_lock(events), raising=True
    )
    monkeypatch.setattr(vis_module, "content_hash_lock", noop_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module.VideoImportService,
        "_get_existing_completed_video",
        _no_existing_completed_video,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module.VideoImportService,
        "_ensure_pipeline_storage_budget",
        _noop_pipeline_storage_budget,
        raising=True,
    )

    def fake_create_sensitive_copy_for_local_source(
        file_path: Path,
        destination: Path,
        ctx: ImportContext,
    ) -> Path:
        return sensitive_path

    def fake_create_or_retrieve_local_source(
        ctx: ImportContext,
    ) -> tuple[DummyVideo, bool, bool]:
        return dummy_video, False, True

    def fake_mark_processing_local_source(
        video: DummyVideo,
        ctx: ImportContext,
    ) -> None:
        events.append(("mark_processing", video))

    def fake_finalize_success_local_source(ctx: ImportContext) -> None:
        events.append(("finalize_success", _required_context_path(ctx.anonymized_path)))

    monkeypatch.setattr(
        vis_module,
        "create_sensitive_copy",
        fake_create_sensitive_copy_for_local_source,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "create_or_retrieve_video_file",
        fake_create_or_retrieve_local_source,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "get_or_create_video_state",
        _get_dummy_video_state,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "mark_instance_processing_started",
        fake_mark_processing_local_source,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "finalize_video_success",
        fake_finalize_success_local_source,
        raising=True,
    )

    service = VideoImportService(anonymizer=DummyAnonymizer())
    result = service.import_and_anonymize_fenced(
        source_path,
        center_name="center",
        processor_name="processor",
        execution_fence=_test_fence(),
    )

    assert result is dummy_video
    assert events.count(("ensure_enter", raw_materialized)) == 1
    assert ("anonymize_path", raw_materialized) in events
    assert ("validated_hash", get_file_hash(raw_materialized)) in events
    assert ("validated_width", 640) in events
    assert ("finalize_success", tmp_path / "anonymized.mp4") in events


@pytest.mark.unit
def test_verified_local_raw_source_initializes_video_meta_on_same_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    source_path = tmp_path / "upload.mp4"
    source_path.write_bytes(b"uploaded-source")
    raw_materialized = tmp_path / "raw-materialized.mp4"
    raw_materialized.write_bytes(b"canonical-raw-source")
    events: list[tuple[object, ...]] = []

    video = VideoFile(raw_video_hash="same-source-video", width=None, height=None)

    def ensure_local_raw_file() -> nullcontext[Path]:
        return nullcontext(raw_materialized)

    video.ensure_local_raw_file = ensure_local_raw_file

    def fake_initialize_video_file(
        video_arg: VideoFile,
        *,
        local_raw_path: Path,
    ) -> VideoFile:
        events.append(("initialize", Path(local_raw_path)))
        video_arg.width = 640
        video_arg.height = 480
        return video_arg

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(
        vis_module,
        "initialize_video_file",
        fake_initialize_video_file,
        raising=True,
    )

    with local_raw_source_context(video) as local_raw_path:
        initialized_video = vis_module.initialize_video_file(
            video, local_raw_path=local_raw_path
        )
        events.append(("local_source", local_raw_path))
        events.append(("validated_width", initialized_video.width))

    assert events == [
        ("initialize", raw_materialized),
        ("local_source", raw_materialized),
        ("validated_width", 640),
    ]


@pytest.mark.unit
@override_settings(FFMPEG_TRANSCODE_QUALITY_MODE="quality")
def test_normalize_reimport_video_quality_uses_configured_mode_and_replaces_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    source_path = tmp_path / "anonymized.mp4"
    source_path.write_bytes(b"fresh-anonymized-video")
    raw_path = tmp_path / "raw.mp4"
    raw_path.write_bytes(b"raw-video")
    video = VideoFile(id=73, raw_video_hash="stable-video-hash")
    ctx = ImportContext(
        file_path=tmp_path / "raw.mp4",
        center_name="center",
        processor_name="processor",
        file_type="video",
    )
    ctx.current_video = video
    ctx.anonymized_path = source_path
    ctx.validated_raw_source_path = raw_path
    captured: dict[str, object] = {}

    def fake_normalize_video_file(
        **kwargs: object,
    ) -> VideoStorageNormalizationEvidence:
        captured["kwargs"] = kwargs
        source_path.write_bytes(b"quality-normalized-video")
        return _normalization_evidence()

    monkeypatch.setattr(
        vis_module,
        "normalize_video_file",
        fake_normalize_video_file,
        raising=True,
    )

    vis_module._normalize_reimport_video_quality(ctx)

    assert source_path.read_bytes() == b"quality-normalized-video"
    assert captured["kwargs"] == {
        "input_path": source_path,
        "reference_path": raw_path,
        "quality_mode": "quality",
        "segments": [],
    }
    assert ctx.storage_normalization_evidence is not None
    assert ctx.current_video is video
    assert video.pk == 73


@pytest.mark.unit
@override_settings(FFMPEG_TRANSCODE_QUALITY_MODE="balanced")
def test_normalize_reimport_video_quality_keeps_fresh_output_on_ffmpeg_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    source_path = tmp_path / "anonymized.mp4"
    source_path.write_bytes(b"fresh-anonymized-video")
    raw_path = tmp_path / "raw.mp4"
    raw_path.write_bytes(b"raw-video")
    ctx = ImportContext(
        file_path=tmp_path / "raw.mp4",
        center_name="center",
        processor_name="processor",
        file_type="video",
    )
    ctx.anonymized_path = source_path
    ctx.validated_raw_source_path = raw_path

    def fail_normalize_video_file(
        **kwargs: object,
    ) -> VideoStorageNormalizationEvidence:
        assert kwargs["input_path"] == source_path
        assert kwargs["reference_path"] == raw_path
        assert kwargs["quality_mode"] == "balanced"
        raise RuntimeError("failed to normalize")

    monkeypatch.setattr(
        vis_module,
        "normalize_video_file",
        fail_normalize_video_file,
        raising=True,
    )

    with pytest.raises(RuntimeError, match="failed to normalize"):
        vis_module._normalize_reimport_video_quality(ctx)

    assert source_path.read_bytes() == b"fresh-anonymized-video"


@pytest.mark.unit
def test_ffmpeg_transcode_quality_mode_setting_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from endoreg_db.config import env as env_module

    monkeypatch.delenv("FFMPEG_TRANSCODE_QUALITY_MODE", raising=False)
    assert env_module.get_ffmpeg_transcode_quality_mode() == "balanced"

    monkeypatch.setenv("FFMPEG_TRANSCODE_QUALITY_MODE", " QUALITY ")
    assert env_module.get_ffmpeg_transcode_quality_mode() == "quality"

    monkeypatch.setenv("FFMPEG_TRANSCODE_QUALITY_MODE", "unsupported")
    with pytest.raises(ValueError, match="must be one of"):
        env_module.get_ffmpeg_transcode_quality_mode()


@pytest.mark.unit
@override_settings(FFMPEG_TRANSCODE_QUALITY_MODE="balanced")
def test_reanonymize_transcode_failure_preserves_previous_canonical_video(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    source_path = tmp_path / "raw.mp4"
    source_path.write_bytes(b"raw-video")
    canonical_path = tmp_path / "video-hash.mp4"
    canonical_path.write_bytes(b"previous-processed-video")
    staged_path = tmp_path / "video-hash.part.mp4"
    video = VideoFile(
        id=73,
        raw_video_hash="video-hash",
        center=Center(name="center", center_key="reimport-center"),
    )
    failure_paths: list[Path] = []

    class DummyAnonymizer:
        def anonymize_video(self, ctx: ImportContext) -> ImportContext:
            staged_path.write_bytes(b"fresh-anonymized-video")
            ctx.anonymized_path = staged_path
            return ctx

    def fail_normalize_video_file(
        **kwargs: object,
    ) -> VideoStorageNormalizationEvidence:
        assert kwargs["input_path"] == staged_path
        assert kwargs["reference_path"] == source_path
        assert kwargs["quality_mode"] == "balanced"
        raise RuntimeError("failed to normalize")

    def fake_finalize_failure(
        ctx: ImportContext,
        *,
        preserve_existing_video_artifacts: bool = False,
    ) -> None:
        assert preserve_existing_video_artifacts is True
        failed_path = _required_context_path(ctx.anonymized_path)
        failure_paths.append(failed_path)
        failed_path.unlink()
        ctx.anonymized_path = None

    def fake_get_video_import_context_names(_video: VideoFile) -> tuple[str, str]:
        return "center", "processor"

    def fake_mark_instance_processing_started(
        _video: VideoFile,
        _ctx: ImportContext,
    ) -> None:
        return None

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(vis_module, "file_lock", noop_file_lock, raising=True)
    monkeypatch.setattr(vis_module, "content_hash_lock", noop_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module,
        "get_video_import_context_names",
        fake_get_video_import_context_names,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "mark_instance_processing_started",
        fake_mark_instance_processing_started,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "finalize_video_success",
        _fail_success_finalize,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "finalize_failure",
        fake_finalize_failure,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "normalize_video_file",
        fail_normalize_video_file,
        raising=True,
    )

    service = VideoImportService(anonymizer=DummyAnonymizer())

    with pytest.raises(RuntimeError, match="failed to normalize"):
        service.reanonymize_existing_video_fenced(
            video, source_path=source_path, execution_fence=_test_fence()
        )

    assert failure_paths == [staged_path]
    assert canonical_path.read_bytes() == b"previous-processed-video"
    assert not staged_path.exists()
    assert video.pk == 73


@pytest.mark.unit
def test_reanonymize_existing_video_skips_import_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    def prepare_unit(
        ctx: ImportContext, prepare: Callable[[ImportContext], ImportContext]
    ) -> nullcontext[ImportContext]:
        return nullcontext(prepare(ctx))

    def clear_unit(_ctx: ImportContext) -> None:
        pass

    monkeypatch.setattr(vis_module, "prepared_import_artifact", prepare_unit)
    monkeypatch.setattr(vis_module, "clear_import_checkpoint", clear_unit)

    source_path = tmp_path / "raw.mp4"
    source_path.write_bytes(b"raw-video")
    events: list[tuple[object, ...]] = []

    video = VideoFile(
        raw_video_hash="video-hash",
        center=Center(
            name="university_hospital_wuerzburg", center_key="reimport-center"
        ),
    )
    monkeypatch.setattr(video, "resolved_import_context", False, raising=False)

    class DummyAnonymizer:
        def anonymize_video(self, ctx: ImportContext) -> ImportContext:
            assert ctx.center_key == "reimport-center"
            events.append(
                (
                    "anonymize",
                    ctx.current_video,
                    Path(ctx.file_path),
                    _required_context_path(ctx.local_source_path),
                    ctx.sensitive_path,
                    ctx.retry,
                )
            )
            ctx.anonymized_path = tmp_path / "anon.mp4"
            ctx.anonymized_path.write_bytes(b"anon")
            return ctx

    def fail_create_sensitive_copy(
        src: Path,
        root: Path,
        ctx: ImportContext,
    ) -> None:
        raise AssertionError("re-anonymization should not create a sensitive copy")

    def fake_get_video_import_context_names(video_arg: VideoFile) -> tuple[str, str]:
        monkeypatch.setattr(video_arg, "resolved_import_context", True, raising=False)
        return "university_hospital_wuerzburg", "olympus_cv_1500"

    def fake_mark_reanonymize_started(
        instance: VideoFile,
        ctx: ImportContext,
    ) -> None:
        events.append(("started", instance, ctx.current_video))

    def fake_reanonymize_success(ctx: ImportContext) -> None:
        events.append(("success", ctx.current_video, ctx.anonymized_path))

    def fake_normalize_reimport_video_quality(ctx: ImportContext) -> None:
        events.append(("normalize_quality", ctx.current_video, ctx.anonymized_path))

    fake_file_lock = make_fake_file_lock(events, enter_event="file_lock")
    fake_hash_lock = make_fake_hash_lock(events, enter_event="hash_lock")

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(vis_module, "file_lock", fake_file_lock, raising=True)
    monkeypatch.setattr(vis_module, "content_hash_lock", fake_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module, "create_sensitive_copy", fail_create_sensitive_copy, raising=True
    )
    monkeypatch.setattr(
        vis_module,
        "get_video_import_context_names",
        fake_get_video_import_context_names,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "mark_instance_processing_started",
        fake_mark_reanonymize_started,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "finalize_video_success",
        fake_reanonymize_success,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "_normalize_reimport_video_quality",
        fake_normalize_reimport_video_quality,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "finalize_failure",
        _fail_reanonymize_finalize_failure,
        raising=True,
    )

    service = VideoImportService(anonymizer=DummyAnonymizer())

    result = service.reanonymize_existing_video_fenced(
        video, source_path=source_path, execution_fence=_test_fence()
    )

    assert result is video
    assert getattr(video, "resolved_import_context") is True
    assert events[0] == ("file_lock", source_path)
    assert events[1][0] == "hash_lock"
    assert events[2] == ("started", video, video)
    assert events[3] == (
        "anonymize",
        video,
        source_path,
        source_path,
        None,
        True,
    )
    assert events[4] == ("normalize_quality", video, tmp_path / "anon.mp4")
    assert events[5] == ("success", video, tmp_path / "anon.mp4")


@pytest.mark.unit
def test_import_and_anonymize_short_circuit_cleans_duplicate_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    unit_import_checkpoints: None,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    monkeypatch.setattr(vis_module, "get_or_create_video_state", _get_dummy_video_state)

    import_dir = tmp_path / "import"
    sensitive_dir = tmp_path / "managed" / "sensitive_videos"
    canonical_raw = sensitive_dir / "video-hash.mp4"
    source_path = import_dir / "duplicate.mp4"
    staged_sensitive = sensitive_dir / "duplicate.mp4"

    import_dir.mkdir(parents=True, exist_ok=True)
    sensitive_dir.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"source")
    staged_sensitive.write_bytes(b"staged")
    canonical_raw.write_bytes(b"canonical")

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(
        vis_module, "_video_import_dir", lambda: import_dir, raising=True
    )
    _allow_staging_cleanup_roots(monkeypatch, import_dir, sensitive_dir)

    def fake_create_sensitive_copy(
        src: Path,
        sensitive_root: Path,
        ctx: ImportContext,
    ) -> Path:
        return staged_sensitive

    class DummyState:
        anonymization_validated = False

    class DummyVideo:
        pk = 1
        state = DummyState()
        raw_video_hash = "video-hash"

        def get_or_create_state(self) -> DummyState:
            return self.state

        def get_raw_file_path(self) -> Path:
            return canonical_raw

        @property
        def raw_file(self) -> Path:
            return canonical_raw

    def fake_create_or_retrieve_duplicate(
        ctx: ImportContext,
    ) -> tuple[DummyVideo, bool, bool]:
        return DummyVideo(), True, False

    monkeypatch.setattr(vis_module, "file_lock", noop_file_lock, raising=True)
    monkeypatch.setattr(vis_module, "content_hash_lock", noop_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module, "create_sensitive_copy", fake_create_sensitive_copy, raising=True
    )
    monkeypatch.setattr(
        vis_module,
        "create_or_retrieve_video_file",
        fake_create_or_retrieve_duplicate,
        raising=True,
    )

    service = VideoImportService()

    result = service.import_and_anonymize_fenced(
        file_path=source_path,
        center_name="university_hospital_wuerzburg",
        processor_name="olympus_cv_1500",
        execution_fence=_test_fence(),
    )

    assert result is not None
    assert result.pk == 1
    assert canonical_raw.exists()
    assert not staged_sensitive.exists()
    assert not source_path.exists()


@pytest.mark.unit
def test_import_and_anonymize_acquires_content_hash_lock_before_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    unit_import_checkpoints: None,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module
    from endoreg_db.utils.file_operations import atomic_write_file

    monkeypatch.setattr(vis_module, "get_or_create_video_state", _get_dummy_video_state)

    source_path = tmp_path / "import" / "watcher.mp4"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"video")

    events: list[tuple[object, ...]] = []
    sensitive_path = tmp_path / "managed" / "sensitive_videos" / source_path.name
    canonical_raw = tmp_path / "canonical" / "video-hash.mp4"
    atomic_write_file(destination=canonical_raw, content=[b"canonical"])
    _allow_staging_cleanup_roots(monkeypatch, sensitive_path.parent)

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )

    fake_file_lock = make_fake_file_lock(
        events, enter_event="file_lock_enter", exit_event="file_lock_exit"
    )
    fake_hash_lock = make_fake_hash_lock(
        events,
        enter_event="hash_lock_enter",
        exit_event="hash_lock_exit",
        include_lock_root=True,
    )

    def fake_create_sensitive_copy(
        src: Path,
        sensitive_root: Path,
        ctx: ImportContext,
    ) -> Path:
        events.append(("create_sensitive_copy", Path(src)))
        atomic_write_file(destination=sensitive_path, content=[src.read_bytes()])
        return sensitive_path

    class DummyVideo:
        def __init__(self) -> None:
            self.pk = 1
            self.state = SimpleNamespace(anonymization_validated=False)
            self.raw_video_hash = "video-hash"
            self.sensitive_meta = object()

        def get_or_create_state(self) -> SimpleNamespace:
            return self.state

        def get_raw_file_path(self) -> Path:
            return canonical_raw

        @property
        def raw_file(self) -> Path:
            return canonical_raw

    def fake_create_or_retrieve(ctx: ImportContext) -> tuple[DummyVideo, bool, bool]:
        events.append(("create_or_retrieve", ctx.file_hash))
        return DummyVideo(), False, False

    monkeypatch.setattr(vis_module, "file_lock", fake_file_lock, raising=True)
    monkeypatch.setattr(vis_module, "content_hash_lock", fake_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module, "create_sensitive_copy", fake_create_sensitive_copy, raising=True
    )
    monkeypatch.setattr(
        vis_module,
        "create_or_retrieve_video_file",
        fake_create_or_retrieve,
        raising=True,
    )

    service = VideoImportService()

    result = service.import_and_anonymize_fenced(
        file_path=source_path,
        center_name="university_hospital_wuerzburg",
        processor_name="olympus_cv_1500",
        execution_fence=_test_fence(),
    )

    assert result is not None
    assert result.pk == 1
    assert events[0] == ("file_lock_enter", source_path)
    assert events[1][0] == "hash_lock_enter"
    assert events[2] == ("create_sensitive_copy", source_path)
    assert events[3][0] == "create_or_retrieve"

    assert canonical_raw.read_bytes() == b"canonical"
    assert source_path.exists()
    assert not sensitive_path.exists()


@pytest.mark.unit
def test_import_and_anonymize_checks_pipeline_storage_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    source_path = tmp_path / "import" / "watcher.mp4"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"video-bytes")

    events: list[tuple[object, ...]] = []

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )

    fake_file_lock = make_fake_file_lock(events, enter_event="file_lock_enter")
    fake_hash_lock = make_fake_hash_lock(events, enter_event="hash_lock_enter")

    def fake_disk_usage(path: Path) -> object:
        return shutil._ntuple_diskusage(total=10_000, used=9_999, free=1)

    monkeypatch.setattr(vis_module, "file_lock", fake_file_lock, raising=True)
    monkeypatch.setattr(vis_module, "content_hash_lock", fake_hash_lock, raising=True)
    monkeypatch.setattr(
        "endoreg_db.utils.file_operations.shutil.disk_usage", fake_disk_usage
    )

    service = VideoImportService()

    with pytest.raises(InsufficientStorageError):
        service.import_and_anonymize_fenced(
            file_path=source_path,
            center_name="university_hospital_wuerzburg",
            processor_name="olympus_cv_1500",
            execution_fence=_test_fence(),
        )

    assert ("file_lock_enter", source_path) in events
    assert any(event[0] == "hash_lock_enter" for event in events)


@pytest.mark.unit
def test_import_and_anonymize_duplicate_success_skips_storage_preflight_and_staging(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    source_path = tmp_path / "import" / "duplicate.mp4"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"video")

    events: list[tuple[object, ...]] = []

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(
        vis_module,
        "_video_import_dir",
        _path_provider(source_path.parent),
        raising=True,
    )
    _allow_staging_cleanup_roots(monkeypatch, source_path.parent)

    fake_file_lock = make_fake_file_lock(events, enter_event="file_lock_enter")
    fake_hash_lock = make_fake_hash_lock(events, enter_event="hash_lock_enter")

    existing_video = _completed_video_file(
        file_hash=get_file_hash(source_path),
        original_file_name=source_path.name,
    )

    def has_history_for_hash(file_hash: str, success: bool) -> bool:
        return success

    def get_video_by_content_hash(file_hash: str) -> VideoFile:
        return existing_video

    def check_video_media_integrity(
        *args: object,
        **kwargs: object,
    ) -> SimpleNamespace:
        assert args[0] is existing_video
        return SimpleNamespace(ok=True, reason="ok")

    monkeypatch.setattr(vis_module, "file_lock", fake_file_lock, raising=True)
    monkeypatch.setattr(vis_module, "content_hash_lock", fake_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module.ProcessingHistory,
        "has_history_for_hash",
        staticmethod(has_history_for_hash),
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "get_video_by_content_hash",
        get_video_by_content_hash,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "check_video_media_integrity",
        check_video_media_integrity,
        raising=True,
    )

    def fail_storage_budget(self: VideoImportService, path: Path) -> NoReturn:
        raise AssertionError(
            "storage preflight should be skipped for completed duplicates"
        )

    def fail_create_sensitive_copy(
        src: Path,
        root: Path,
        ctx: ImportContext,
    ) -> NoReturn:
        raise AssertionError(
            "sensitive copy should be skipped for completed duplicates"
        )

    monkeypatch.setattr(
        VideoImportService,
        "_ensure_pipeline_storage_budget",
        fail_storage_budget,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module, "create_sensitive_copy", fail_create_sensitive_copy, raising=True
    )

    hls_ready_calls: list[int] = []

    def ensure_hls_ready(
        video: VideoFile,
        *,
        force: bool = False,
        execution_guard: Callable[[], None] | None = None,
    ) -> None:
        assert force is False
        assert execution_guard is not None
        execution_guard()
        hls_ready_calls.append(int(video.pk))

    monkeypatch.setattr(
        vis_module,
        "ensure_video_hls",
        ensure_hls_ready,
        raising=True,
    )

    service = VideoImportService()
    result = service.import_and_anonymize_fenced(
        file_path=source_path,
        center_name="university_hospital_wuerzburg",
        processor_name="olympus_cv_1500",
        execution_fence=_test_fence(),
    )

    assert result is not None
    assert result.pk == 1
    assert ("file_lock_enter", source_path) in events
    assert any(event[0] == "hash_lock_enter" for event in events)
    assert hls_ready_calls == [1]
    assert not source_path.exists()


@pytest.mark.unit
def test_import_and_anonymize_completed_duplicate_removes_import_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    import_dir = tmp_path / "import"
    source_path = import_dir / "completed-duplicate.mp4"
    import_dir.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"video")

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(
        vis_module, "_video_import_dir", _path_provider(import_dir), raising=True
    )
    _allow_staging_cleanup_roots(monkeypatch, import_dir)

    existing_video = _completed_video_file(
        file_hash=get_file_hash(source_path),
        original_file_name=source_path.name,
    )

    def has_history_for_hash(file_hash: str, success: bool) -> bool:
        return success

    def get_video_by_content_hash(file_hash: str) -> VideoFile:
        return existing_video

    def check_video_media_integrity(
        *args: object,
        **kwargs: object,
    ) -> SimpleNamespace:
        assert args[0] is existing_video
        return SimpleNamespace(ok=True, reason="ok")

    monkeypatch.setattr(vis_module, "file_lock", noop_file_lock, raising=True)
    monkeypatch.setattr(vis_module, "content_hash_lock", noop_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module.ProcessingHistory,
        "has_history_for_hash",
        staticmethod(has_history_for_hash),
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "get_video_by_content_hash",
        get_video_by_content_hash,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "check_video_media_integrity",
        check_video_media_integrity,
        raising=True,
    )

    def fail_storage_budget(self: VideoImportService, path: Path) -> NoReturn:
        raise AssertionError(
            "storage preflight should be skipped for completed duplicates"
        )

    def fail_create_sensitive_copy(
        src: Path,
        root: Path,
        ctx: ImportContext,
    ) -> NoReturn:
        raise AssertionError(
            "sensitive copy should be skipped for completed duplicates"
        )

    monkeypatch.setattr(
        VideoImportService,
        "_ensure_pipeline_storage_budget",
        fail_storage_budget,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module, "create_sensitive_copy", fail_create_sensitive_copy, raising=True
    )

    service = VideoImportService()
    result = service.import_and_anonymize_fenced(
        file_path=source_path,
        center_name="university_hospital_wuerzburg",
        processor_name="olympus_cv_1500",
        execution_fence=_test_fence(),
    )

    assert result is not None
    assert result.pk == 1
    assert not source_path.exists()


@pytest.mark.unit
def test_import_and_anonymize_completed_duplicate_keeps_external_source(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    import_dir = tmp_path / "import"
    external_dir = tmp_path / "external"
    source_path = external_dir / "completed-duplicate.mp4"
    import_dir.mkdir(parents=True, exist_ok=True)
    external_dir.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"video")

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(
        vis_module, "_video_import_dir", _path_provider(import_dir), raising=True
    )

    existing_video = _completed_video_file(
        file_hash=get_file_hash(source_path),
        original_file_name=source_path.name,
    )

    def has_history_for_hash(file_hash: str, success: bool) -> bool:
        return success

    def get_video_by_content_hash(file_hash: str) -> VideoFile:
        return existing_video

    def check_video_media_integrity(
        *args: object,
        **kwargs: object,
    ) -> SimpleNamespace:
        assert args[0] is existing_video
        return SimpleNamespace(ok=True, reason="ok")

    monkeypatch.setattr(vis_module, "file_lock", noop_file_lock, raising=True)
    monkeypatch.setattr(vis_module, "content_hash_lock", noop_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module.ProcessingHistory,
        "has_history_for_hash",
        staticmethod(has_history_for_hash),
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "get_video_by_content_hash",
        get_video_by_content_hash,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "check_video_media_integrity",
        check_video_media_integrity,
        raising=True,
    )

    def fail_storage_budget(self: VideoImportService, path: Path) -> NoReturn:
        raise AssertionError(
            "storage preflight should be skipped for completed duplicates"
        )

    def fail_create_sensitive_copy(
        src: Path,
        root: Path,
        ctx: ImportContext,
    ) -> NoReturn:
        raise AssertionError(
            "sensitive copy should be skipped for completed duplicates"
        )

    monkeypatch.setattr(
        VideoImportService,
        "_ensure_pipeline_storage_budget",
        fail_storage_budget,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module, "create_sensitive_copy", fail_create_sensitive_copy, raising=True
    )

    service = VideoImportService()
    result = service.import_and_anonymize_fenced(
        file_path=source_path,
        center_name="university_hospital_wuerzburg",
        processor_name="olympus_cv_1500",
        execution_fence=_test_fence(),
    )

    assert result is not None
    assert result.pk == 1
    assert source_path.exists()


@pytest.mark.unit
def test_import_and_anonymize_success_history_unusable_processed_file_self_heals(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    normalized_dummy_video: None,
    unit_import_checkpoints: None,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module
    from endoreg_db.services.hub.media_integrity import (
        MediaIntegrityResult,
        MediaIntegrityStatus,
    )

    import_dir = tmp_path / "import"
    source_path = import_dir / "unusable-processed-file-success-history.mp4"
    import_dir.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"video")
    sensitive_path = tmp_path / "managed" / "sensitive_videos" / source_path.name
    events: list[tuple[object, ...]] = []

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(
        vis_module, "_video_import_dir", _path_provider(import_dir), raising=True
    )

    class DummyState:
        anonymization_validated = False

    class DummyVideo:
        center = Center(name="university_hospital_wuerzburg")
        processed_file = None
        pk = 1
        state = DummyState()
        raw_video_hash = "video-hash"
        raw_file = sensitive_path
        sensitive_meta = object()
        original_file_name = source_path.name

        def get_or_create_state(self) -> DummyState:
            return self.state

        def get_raw_file_path(self) -> Path:
            return sensitive_path

    dummy_video = DummyVideo()
    integrity_result = MediaIntegrityResult(
        ok=False,
        status=MediaIntegrityStatus.ARTIFACT_MISSING,
        reason="Required video artifact(s) are not usable: processed_file.",
        content_hash=get_file_hash(source_path),
        media_pk=1,
        missing_artifacts=("processed_file",),
    )

    class DummyAnonymizer:
        def anonymize_video(self, ctx: ImportContext) -> ImportContext:
            events.append(
                (
                    "anonymize",
                    Path(ctx.file_path),
                    _required_context_path(ctx.sensitive_path),
                )
            )
            ctx.anonymized_path = (
                tmp_path / "managed" / "anonymized_videos" / "video.mp4"
            )
            ctx.anonymized_path.parent.mkdir(parents=True, exist_ok=True)
            ctx.anonymized_path.write_bytes(b"anon")
            return ctx

    def has_history_for_hash(file_hash: str, success: bool) -> bool:
        return success

    def get_video_by_content_hash(file_hash: str) -> DummyVideo:
        return dummy_video

    def check_video_media_integrity(
        *args: object,
        **kwargs: object,
    ):
        return integrity_result

    def fake_storage_budget(
        self: VideoImportService,
        path: Path,
    ) -> None:
        events.append(("storage_budget", Path(path)))

    def fake_create_sensitive_copy(
        src: Path,
        root: Path,
        ctx: ImportContext,
    ) -> Path:
        events.append(("create_sensitive_copy", Path(src)))
        sensitive_path.parent.mkdir(parents=True, exist_ok=True)
        sensitive_path.write_bytes(Path(src).read_bytes())
        return sensitive_path

    def fake_create_or_retrieve(ctx: ImportContext) -> tuple[DummyVideo, bool, bool]:
        return dummy_video, False, True

    def fake_mark_processing_started(video: DummyVideo, ctx: ImportContext) -> None:
        events.append(("mark_processing_started", video.pk))

    def fake_finalize_video_success(ctx: ImportContext) -> None:
        events.append(
            ("finalize_video_success", _required_context_path(ctx.anonymized_path))
        )

    monkeypatch.setattr(vis_module, "file_lock", noop_file_lock, raising=True)
    monkeypatch.setattr(vis_module, "content_hash_lock", noop_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module.ProcessingHistory,
        "has_history_for_hash",
        staticmethod(has_history_for_hash),
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "get_video_by_content_hash",
        get_video_by_content_hash,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "check_video_media_integrity",
        check_video_media_integrity,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module.VideoImportService,
        "_ensure_pipeline_storage_budget",
        fake_storage_budget,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "create_sensitive_copy",
        fake_create_sensitive_copy,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "create_or_retrieve_video_file",
        fake_create_or_retrieve,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "get_or_create_video_state",
        _get_dummy_video_state,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "mark_instance_processing_started",
        fake_mark_processing_started,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "finalize_video_success",
        fake_finalize_video_success,
        raising=True,
    )

    service = VideoImportService(anonymizer=DummyAnonymizer())
    result = service.import_and_anonymize_fenced(
        file_path=source_path,
        center_name="university_hospital_wuerzburg",
        processor_name="olympus_cv_1500",
        execution_fence=_test_fence(),
    )

    assert result is dummy_video
    assert ("storage_budget", source_path) in events
    assert ("create_sensitive_copy", source_path) in events
    assert ("anonymize", source_path, sensitive_path) in events
    assert any(event[0] == "finalize_video_success" for event in events)

    assert source_path.exists()


@pytest.mark.unit
def test_same_content_imports_serialize_and_only_one_runs_heavy_work(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    normalized_dummy_video: None,
    unit_import_checkpoints: None,
) -> None:
    import endoreg_db.import_files.video_import_service as vis_module

    monkeypatch.setattr(vis_module, "get_or_create_video_state", _get_dummy_video_state)

    import_dir = tmp_path / "import"
    source_a = import_dir / "same_a.mp4"
    source_b = import_dir / "same_b.mp4"
    import_dir.mkdir(parents=True, exist_ok=True)
    payload = b"same-video-content"
    source_a.write_bytes(payload)
    source_b.write_bytes(payload)

    sensitive_root = tmp_path / "managed" / "sensitive_videos"
    anonym_root = tmp_path / "managed" / "anonymized_videos"
    canonical_raw = sensitive_root / "video-hash.mp4"
    sensitive_root.mkdir(parents=True, exist_ok=True)
    anonym_root.mkdir(parents=True, exist_ok=True)

    thread_lock = threading.Lock()
    first_started = threading.Event()
    allow_first_finish = threading.Event()
    create_calls: list[str] = []
    anonymize_calls: list[str] = []
    results: dict[str, _VideoImportResultLike] = {}
    has_success_history = False

    monkeypatch.setattr(
        vis_module, "validate_directories", _noop_validate_directories, raising=True
    )
    monkeypatch.setattr(
        vis_module, "_video_import_dir", _path_provider(import_dir), raising=True
    )
    _allow_staging_cleanup_roots(monkeypatch, import_dir, sensitive_root)

    fake_hash_lock = make_fake_hash_lock(thread_lock=thread_lock)

    def fake_create_sensitive_copy(
        src: Path,
        sensitive_dir: Path,
        ctx: ImportContext,
    ) -> Path:
        staged = sensitive_root / src.name
        staged.write_bytes(src.read_bytes())
        create_calls.append(src.name)
        return staged

    class DummyState:
        anonymization_validated = False

    class DummyVideo:
        center = Center(name="university_hospital_wuerzburg")
        processed_file = None
        pk = 1
        raw_video_hash = "video-hash"
        sensitive_meta = object()
        raw_file = canonical_raw

        def __init__(self) -> None:
            self.state = DummyState()

        def get_or_create_state(self) -> DummyState:
            return self.state

        def get_raw_file_path(self) -> Path:
            return canonical_raw

    state_video: DummyVideo | None = None

    def fake_create_or_retrieve(ctx: ImportContext) -> tuple[DummyVideo, bool, bool]:
        nonlocal has_success_history, state_video
        if not has_success_history:
            if state_video is None:
                state_video = DummyVideo()
            first_started.set()
            allow_first_finish.wait(timeout=5)
            return state_video, False, True
        if state_video is None:
            state_video = DummyVideo()
        return state_video, True, False

    def has_history_for_hash(file_hash: str, success: bool) -> bool:
        return success and has_success_history

    def get_video_by_content_hash(file_hash: str) -> DummyVideo:
        assert state_video is not None
        return state_video

    def check_video_media_integrity(
        *args: object,
        **kwargs: object,
    ) -> SimpleNamespace:
        return SimpleNamespace(ok=True, reason="ok")

    def fake_mark_processing_started(
        instance: _VideoImportResultLike,
        ctx: ImportContext,
    ) -> None:
        return None

    def fake_finalize_video_success(ctx: ImportContext) -> None:
        nonlocal has_success_history
        canonical_raw.write_bytes(b"canonical-raw")
        has_success_history = True
        return None

    class DummyAnonymizer:
        def anonymize_video(self, ctx: ImportContext) -> ImportContext:
            anonymize_calls.append(Path(ctx.file_path).name)
            assert ctx.current_video is not None
            raw_video_hash = getattr(ctx.current_video, "raw_video_hash")
            ctx.anonymized_path = anonym_root / f"{raw_video_hash}.mp4"
            ctx.anonymized_path.write_bytes(b"anon")
            return ctx

    monkeypatch.setattr(vis_module, "file_lock", noop_file_lock, raising=True)
    monkeypatch.setattr(vis_module, "content_hash_lock", fake_hash_lock, raising=True)
    monkeypatch.setattr(
        vis_module.ProcessingHistory,
        "has_history_for_hash",
        staticmethod(has_history_for_hash),
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "get_video_by_content_hash",
        get_video_by_content_hash,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "check_video_media_integrity",
        check_video_media_integrity,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module, "create_sensitive_copy", fake_create_sensitive_copy, raising=True
    )
    monkeypatch.setattr(
        vis_module,
        "create_or_retrieve_video_file",
        fake_create_or_retrieve,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module,
        "mark_instance_processing_started",
        fake_mark_processing_started,
        raising=True,
    )
    monkeypatch.setattr(
        vis_module, "finalize_video_success", fake_finalize_video_success, raising=True
    )

    service = VideoImportService()
    service.anonymizer = DummyAnonymizer()

    def run_import(name: str, path: Path) -> None:
        result = service.import_and_anonymize_fenced(
            file_path=path,
            center_name="university_hospital_wuerzburg",
            processor_name="olympus_cv_1500",
            execution_fence=_test_fence(),
        )
        assert result is not None
        results[name] = result

    thread_a = threading.Thread(target=run_import, args=("a", source_a))
    thread_b = threading.Thread(target=run_import, args=("b", source_b))

    thread_a.start()
    assert first_started.wait(timeout=5)
    thread_b.start()
    allow_first_finish.set()
    thread_a.join(timeout=5)
    thread_b.join(timeout=5)

    assert not thread_a.is_alive()
    assert not thread_b.is_alive()
    assert results["a"].pk == 1
    assert results["b"].pk == 1
    assert len(anonymize_calls) == 1
    assert create_calls == ["same_a.mp4"]
    assert not (sensitive_root / "same_b.mp4").exists()
    assert not source_b.exists()
