# pyright: reportPrivateUsage=false, reportUnknownArgumentType=false, reportUnknownLambdaType=false

"""Focused unit tests for the video import orchestration boundaries."""

from __future__ import annotations

import sys
from contextlib import nullcontext
from pathlib import Path

from types import ModuleType, SimpleNamespace
from typing import cast
from unittest.mock import Mock, call

import pytest
from endoreg_db.services.imports.execution import ImportExecutionFence


def _test_guard() -> None:
    pass


def _test_fence() -> ImportExecutionFence:
    return ImportExecutionFence("a" * 32, _test_guard, nullcontext)


from django.test import override_settings
from pydantic import ValidationError

from endoreg_db.import_files import video_import_service as sut
from endoreg_db.import_files.context.import_context import ImportContext
from endoreg_db.models import Center
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.state.video import VideoState
from endoreg_db.schemas.video_storage import (
    VideoArtifactProbe,
    VideoStorageNormalizationEvidence,
)
from endoreg_db.services.hub.media_integrity import (
    MediaIntegrityResult,
    MediaIntegrityStatus,
)

CONTENT_HASH = "a" * 64


def _context(path: Path, **values: object) -> ImportContext:
    data: dict[str, object] = {
        "file_path": path,
        "center_name": "test-center",
        "processor_name": "test-processor",
        "file_type": "video",
    }
    data.update(values)
    return ImportContext.model_validate(data)


def _patch_import_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    existing_video: object | None = None,
) -> None:
    """Replace the owned import path's external boundaries."""
    _patch_completed_import_boundaries(monkeypatch, existing_video=existing_video)
    monkeypatch.setattr(
        sut, "prepared_import_artifact", lambda ctx, prepare: nullcontext(prepare(ctx))
    )
    monkeypatch.setattr(sut, "has_pending_import_checkpoint", Mock(return_value=False))
    monkeypatch.setattr(
        sut.VideoImportService,
        "_verified_local_raw_source",
        lambda _service, _ctx: nullcontext(),
    )
    monkeypatch.setattr(sut, "_sensitive_video_dir", lambda: tmp_path / "sensitive")


def _patch_completed_import_boundaries(
    monkeypatch: pytest.MonkeyPatch, *, existing_video: object | None
) -> None:
    """Replace only boundaries reached while reusing a completed import."""
    monkeypatch.setattr(sut, "clear_import_checkpoint", Mock())
    monkeypatch.setattr(sut, "file_lock", lambda _path: nullcontext())
    monkeypatch.setattr(sut, "content_hash_lock", lambda _hash: nullcontext())
    monkeypatch.setattr(
        sut.VideoImportService,
        "_get_existing_completed_video",
        lambda _service, _ctx: existing_video,
    )


class TestVideoAnonymizerDependencyLoading:
    def test_returns_cached_anonymizer_without_loading_dependencies(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Arrange
        class CachedAnonymizer:
            def anonymize_video(self, ctx: ImportContext) -> ImportContext:
                return ctx

        monkeypatch.setattr(sut, "VideoAnonymizer", CachedAnonymizer)

        # Act
        result = sut._load_video_anonymizer_class()

        # Assert
        assert result is CachedAnonymizer

    def test_normalizes_configured_native_capabilities(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Arrange
        required: list[tuple[str, ...]] = []

        def require_native_capabilities(capabilities: tuple[str, ...]) -> None:
            required.append(capabilities)

        native_module = SimpleNamespace(
            require_native_capabilities=require_native_capabilities
        )
        anonymization_module = ModuleType("video_anonymization")

        class LoadedAnonymizer:
            def anonymize_video(self, ctx: ImportContext) -> ImportContext:
                return ctx

        setattr(anonymization_module, "VideoAnonymizer", LoadedAnonymizer)

        def load_native_module(_name: str) -> object:
            return native_module

        monkeypatch.setattr(sut, "VideoAnonymizer", None)
        monkeypatch.setattr(
            sut,
            "settings",
            SimpleNamespace(LX_ANONYMIZER_REQUIRED_NATIVE_CAPABILITIES="hash, gpu "),
        )
        monkeypatch.setattr(sut, "import_module", load_native_module)
        monkeypatch.setitem(
            sys.modules,
            "endoreg_db.import_files.processing.video_processing.video_anonymization",
            anonymization_module,
        )

        # Act
        result = sut._load_video_anonymizer_class()

        # Assert
        assert result is LoadedAnonymizer
        assert required == [("hash", "gpu")]

    def test_raises_clear_error_when_native_contract_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Arrange
        monkeypatch.setattr(sut, "VideoAnonymizer", None)
        monkeypatch.setattr(
            sut,
            "settings",
            SimpleNamespace(LX_ANONYMIZER_REQUIRED_NATIVE_CAPABILITIES=("hash",)),
        )

        def fail_import(_name: str) -> object:
            raise ImportError("missing native module")

        monkeypatch.setattr(sut, "import_module", fail_import)

        # Act / Assert
        with pytest.raises(RuntimeError, match="native capability contract"):
            sut._load_video_anonymizer_class()

    def test_service_constructs_the_anonymizer_lazily(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Arrange
        constructed: list[bool] = []

        class LoadedAnonymizer:
            def __init__(self) -> None:
                constructed.append(True)

            def anonymize_video(self, ctx: ImportContext) -> ImportContext:
                return ctx

        monkeypatch.setattr(
            sut, "_load_video_anonymizer_class", lambda: LoadedAnonymizer
        )
        service = sut.VideoImportService()

        # Act
        first = service.anonymizer
        second = service.anonymizer

        # Assert
        assert first is second
        assert constructed == [True]


class TestLocalRawSourceResolution:
    def test_prefers_an_instance_provider(self, tmp_path: Path) -> None:
        # Arrange
        raw_path = tmp_path / "raw.mp4"
        video = SimpleNamespace(
            ensure_local_raw_file=lambda: nullcontext(raw_path),
        )

        # Act
        with sut.local_raw_source_context(video) as result:
            resolved = result

        # Assert
        assert resolved == raw_path

    def test_uses_a_class_provider(self, tmp_path: Path) -> None:
        # Arrange
        raw_path = tmp_path / "raw.mp4"

        class VideoLike:
            def ensure_local_raw_file(self):
                return nullcontext(raw_path)

        # Act
        with sut.local_raw_source_context(VideoLike()) as result:
            resolved = result

        # Assert
        assert resolved == raw_path

    def test_uses_managed_storage_for_a_video_file(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        raw_path = tmp_path / "managed.mp4"
        video = VideoFile(raw_video_hash="managed-video")
        monkeypatch.setattr(
            sut,
            "ensure_local_raw_video_file",
            lambda _video: nullcontext(raw_path),
        )

        # Act
        with sut.local_raw_source_context(video) as result:
            resolved = result

        # Assert
        assert resolved == raw_path

    def test_uses_fallback_when_reported_raw_path_is_missing(
        self, tmp_path: Path
    ) -> None:
        # Arrange
        missing_path = tmp_path / "missing.mp4"
        fallback_path = tmp_path / "fallback.mp4"
        video = SimpleNamespace(get_raw_file_path=lambda: missing_path)

        # Act
        with sut.local_raw_source_context(video, fallback_path=fallback_path) as result:
            resolved = result

        # Assert
        assert resolved == fallback_path

    def test_raises_when_no_raw_source_or_fallback_exists(self) -> None:
        # Arrange
        video = SimpleNamespace(raw_video_hash="abc123")

        # Act / Assert
        with pytest.raises(ValueError, match="Video abc123 has no local raw source"):
            sut.local_raw_source_context(video)


class TestQualityModeConfiguration:
    def test_uses_environment_default_when_django_setting_is_absent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Arrange
        monkeypatch.setattr(sut, "settings", SimpleNamespace())
        monkeypatch.setattr(
            sut, "get_ffmpeg_transcode_quality_mode", lambda: "balanced"
        )

        # Act
        result = sut._configured_reimport_transcode_quality_mode()

        # Assert
        assert result == "balanced"

    @pytest.mark.parametrize("configured_mode", ["balanced", "fast", "quality"])
    def test_normalizes_a_supported_django_setting(
        self, monkeypatch: pytest.MonkeyPatch, configured_mode: str
    ) -> None:
        # Arrange
        monkeypatch.setattr(
            sut,
            "settings",
            SimpleNamespace(
                FFMPEG_TRANSCODE_QUALITY_MODE=f" {configured_mode.upper()} "
            ),
        )

        # Act
        result = sut._configured_reimport_transcode_quality_mode()

        # Assert
        assert result == configured_mode

    def test_rejects_an_unsupported_django_setting(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Arrange
        monkeypatch.setattr(
            sut,
            "settings",
            SimpleNamespace(FFMPEG_TRANSCODE_QUALITY_MODE="unbounded"),
        )

        # Act / Assert
        with pytest.raises(ValueError, match="must be one of"):
            sut._configured_reimport_transcode_quality_mode()

    def test_uses_environment_default_when_django_settings_are_unconfigured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Arrange
        class UnconfiguredSettings:
            def __getattr__(self, _name: str) -> object:
                raise sut.ImproperlyConfigured("settings unavailable")

        monkeypatch.setattr(sut, "settings", UnconfiguredSettings())
        monkeypatch.setattr(
            sut, "get_ffmpeg_transcode_quality_mode", lambda: "balanced"
        )

        # Act
        result = sut._configured_reimport_transcode_quality_mode()

        # Assert
        assert result == "balanced"


class TestFailureOwnership:
    @pytest.mark.parametrize("preserve_existing", [False, True])
    def test_finalizes_only_after_execution_guard_succeeds(
        self,
        preserve_existing: bool,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # Arrange
        events: list[object] = []
        ctx = _context(
            tmp_path / "input.mp4", execution_guard=lambda: events.append("guard")
        )

        def finalize(_ctx: ImportContext, **kwargs: object) -> None:
            events.append(kwargs)

        monkeypatch.setattr(sut, "finalize_failure", finalize)

        # Act
        sut._finalize_video_failure_if_owned(
            ctx, preserve_existing_video_artifacts=preserve_existing
        )

        # Assert
        expected_kwargs = {"preserve_existing_video_artifacts": preserve_existing}
        assert events == ["guard", expected_kwargs]

    def test_does_not_finalize_after_execution_guard_fails(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        finalized = False

        def reject() -> None:
            raise RuntimeError("lease lost")

        def finalize(_ctx: ImportContext) -> None:
            nonlocal finalized
            finalized = True

        ctx = _context(tmp_path / "input.mp4", execution_guard=reject)
        monkeypatch.setattr(sut, "finalize_failure", finalize)

        # Act / Assert
        with pytest.raises(RuntimeError, match="lease lost"):
            sut._finalize_video_failure_if_owned(ctx)
        assert finalized is False


class TestNormalizationPreconditions:
    @pytest.mark.parametrize("anonymized_value", [None, ""])
    def test_requires_an_anonymized_output_path(
        self, anonymized_value: object, tmp_path: Path
    ) -> None:
        # Arrange
        ctx = _context(tmp_path / "input.mp4")
        ctx.anonymized_path = cast(Path | None, anonymized_value)

        # Act / Assert
        with pytest.raises(RuntimeError, match="without an anonymized video output"):
            sut._normalize_reimport_video_quality(ctx)

    def test_rejects_an_empty_anonymized_output(self, tmp_path: Path) -> None:
        # Arrange
        output_path = tmp_path / "output.mp4"
        output_path.touch()
        ctx = _context(tmp_path / "input.mp4", anonymized_path=output_path)

        # Act / Assert
        with pytest.raises(RuntimeError, match="missing or empty"):
            sut._normalize_reimport_video_quality(ctx)

    def test_requires_a_validated_raw_reference(self, tmp_path: Path) -> None:
        # Arrange
        output_path = tmp_path / "output.mp4"
        output_path.write_bytes(b"output")
        ctx = _context(tmp_path / "input.mp4", anonymized_path=output_path)

        # Act / Assert
        with pytest.raises(RuntimeError, match="validated raw source"):
            sut._normalize_reimport_video_quality(ctx)


class TestImportInputBoundaries:
    def test_rejects_null_file_path_before_touching_dependencies(self) -> None:
        # Arrange
        service = sut.VideoImportService()

        # Act / Assert
        with pytest.raises(TypeError):
            service.import_and_anonymize_fenced(
                cast(str, None),
                "test-center",
                "test-processor",
                execution_fence=_test_fence(),
            )

    def test_rejects_empty_processor_name(self, tmp_path: Path) -> None:
        # Arrange
        source_path = tmp_path / "input.mp4"
        service = sut.VideoImportService()

        # Act / Assert
        with pytest.raises(ValidationError, match="processor_name"):
            service.import_and_anonymize_fenced(
                source_path, "test-center", "  ", execution_fence=_test_fence()
            )

    def test_empty_center_uses_local_default_before_import(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        service = sut.VideoImportService()
        from endoreg_db.models.administration.center.center import Center

        Center.objects.create(name="Site A", center_key="other-site")
        source = tmp_path / "input.mp4"
        source.write_bytes(b"source")
        _patch_import_boundaries(monkeypatch, tmp_path)
        captured: list[ImportContext] = []

        def stop_at_lookup(ctx: ImportContext) -> None:
            captured.append(ctx)
            raise RuntimeError("lookup boundary")

        monkeypatch.setattr(service, "_get_existing_completed_video", stop_at_lookup)
        with override_settings(
            LX_ANNOTATE_DEFAULT_CENTER="site-a", CENTER_NAME="Site A"
        ):
            with pytest.raises(RuntimeError, match="lookup boundary"):
                service.import_and_anonymize_fenced(
                    source, "  ", "test-processor", execution_fence=_test_fence()
                )
        assert captured[0].center_name == "Site A"
        assert captured[0].center_key == "site-a"

    def test_fenced_entrypoint_forwards_one_complete_execution_capability(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        source_path = tmp_path / "input.mp4"
        source_path.write_bytes(b"video")
        attempt_id = "a" * 32
        observed_attempts: list[str] = []
        guard_calls: list[str] = []
        existing_video = VideoFile(
            id=1, raw_video_hash="hash", raw_file="raw/source.mp4"
        )

        def existing_completed(
            _service: sut.VideoImportService, ctx: ImportContext
        ) -> VideoFile:
            observed_attempts.append(ctx.attempt_id)
            return existing_video

        monkeypatch.setattr(sut, "file_lock", lambda _path: nullcontext())
        monkeypatch.setattr(sut, "content_hash_lock", lambda _hash: nullcontext())
        monkeypatch.setattr(
            sut.VideoImportService,
            "_get_existing_completed_video",
            existing_completed,
        )
        monkeypatch.setattr(sut, "ensure_video_hls", Mock())
        monkeypatch.setattr(
            sut.VideoImportService,
            "_cleanup_duplicate_staging",
            lambda _service, _ctx: None,
        )
        service = sut.VideoImportService()

        # Act
        result = service.import_and_anonymize_fenced(
            source_path,
            "test-center",
            "test-processor",
            execution_fence=ImportExecutionFence(
                attempt_id=attempt_id,
                guard=lambda: guard_calls.append("guard"),
                mutation_guard=nullcontext,
            ),
        )

        # Assert
        assert result is existing_video
        assert observed_attempts == [attempt_id]
        assert guard_calls == ["guard", "guard"]

    def test_execution_fence_rejects_an_empty_attempt_id(self) -> None:
        with pytest.raises(
            ValueError, match="requires a lowercase UUID hex attempt_id"
        ):
            ImportExecutionFence(
                attempt_id="  ", guard=lambda: None, mutation_guard=nullcontext
            )


class TestStorageBudget:
    @pytest.mark.parametrize(
        ("free_space", "raises"),
        [(25, False), (24, True)],
    )
    def test_enforces_the_exact_pipeline_budget_boundary(
        self,
        free_space: int,
        raises: bool,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # Arrange
        source_path = tmp_path / "source.mp4"
        source_path.write_bytes(b"x" * 10)

        def disk_usage(_path: Path) -> SimpleNamespace:
            return SimpleNamespace(total=100, used=100 - free_space, free=free_space)

        monkeypatch.setattr(
            "endoreg_db.utils.file_operations.shutil.disk_usage", disk_usage
        )
        service = sut.VideoImportService()

        # Act / Assert
        if raises:
            with pytest.raises(sut.InsufficientStorageError) as exc_info:
                service._ensure_pipeline_storage_budget(source_path)
            assert exc_info.value.required_space == 25
        else:
            service._ensure_pipeline_storage_budget(source_path)


class TestExistingCompletedVideoLookup:
    def test_direct_creator_rejects_cross_center_reuse_before_staging(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        from endoreg_db.services.video_files import _imports

        video = VideoFile(
            id=7,
            raw_video_hash=CONTENT_HASH,
            center=Center(name="test-center", center_key="owning-center"),
        )
        monkeypatch.setattr(
            _imports, "_existing_readable_video", Mock(return_value=video)
        )
        prepare = Mock()
        monkeypatch.setattr(_imports, "_prepare_import_staging", prepare)
        with pytest.raises(ValueError, match="different center"):
            _imports._create_from_file(
                VideoFile,
                tmp_path / "source.mp4",
                "test-center",
                "processor",
                CONTENT_HASH,
                center_key="requesting-center",
            )
        prepare.assert_not_called()

    def test_skips_database_lookup_without_a_string_hash(self, tmp_path: Path) -> None:
        # Arrange
        ctx = _context(tmp_path / "input.mp4")
        service = sut.VideoImportService()

        # Act
        result = service._get_existing_completed_video(ctx)

        # Assert
        assert result is None

    def test_treats_missing_video_row_as_failed_integrity(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        ctx = _context(tmp_path / "input.mp4", file_hash="content-hash")
        service = sut.VideoImportService()

        def has_history_for_hash(*, file_hash: str, success: bool) -> bool:
            return bool(file_hash and success)

        def missing_video(_file_hash: str) -> VideoFile:
            raise VideoFile.DoesNotExist()

        def failed_integrity(
            video: VideoFile | None, *, content_hash: str
        ) -> SimpleNamespace:
            return SimpleNamespace(
                ok=False,
                reason=f"video row missing for {content_hash}",
                video=video,
            )

        monkeypatch.setattr(
            sut.ProcessingHistory,
            "has_history_for_hash",
            has_history_for_hash,
        )
        monkeypatch.setattr(sut, "get_video_by_content_hash", missing_video)
        monkeypatch.setattr(sut, "check_video_media_integrity", failed_integrity)

        # Act
        result = service._get_existing_completed_video(ctx)

        # Assert
        assert result is None
        assert ctx.current_video is None

    def test_preserves_reprocessable_existing_video_on_integrity_failure(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        ctx = _context(tmp_path / "input.mp4", file_hash="content-hash")
        existing_video = VideoFile(
            id=7, raw_video_hash="content-hash", center=Center(name="test-center")
        )
        service = sut.VideoImportService()

        def has_history_for_hash(*, file_hash: str, success: bool) -> bool:
            return bool(file_hash and success)

        monkeypatch.setattr(
            sut.ProcessingHistory,
            "has_history_for_hash",
            has_history_for_hash,
        )
        monkeypatch.setattr(
            sut, "get_video_by_content_hash", lambda _hash: existing_video
        )
        monkeypatch.setattr(
            sut,
            "check_video_media_integrity",
            lambda _video, **_kwargs: SimpleNamespace(
                ok=False, reason="missing output"
            ),
        )
        monkeypatch.setattr(
            sut,
            "video_integrity_failure_allows_existing_video_reprocessing",
            lambda _result: True,
        )

        # Act
        result = service._get_existing_completed_video(ctx)

        # Assert
        assert result is None
        assert ctx.current_video is existing_video

    @pytest.mark.parametrize("has_raw", [False, True])
    @pytest.mark.parametrize("has_checkpoint", [False, True])
    def test_cross_center_history_is_rejected_before_integrity_or_resume(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        has_raw: bool,
        has_checkpoint: bool,
    ) -> None:
        ctx = _context(
            tmp_path / "input.mp4",
            file_hash=CONTENT_HASH,
            center_key="requesting-center",
        )
        video = VideoFile(
            id=7,
            raw_video_hash=CONTENT_HASH,
            center=Center(name="test-center", center_key="owning-center"),
            raw_file="raw/source.mp4" if has_raw else "",
        )
        monkeypatch.setattr(
            sut.ProcessingHistory, "has_history_for_hash", Mock(return_value=True)
        )
        monkeypatch.setattr(sut, "get_video_by_content_hash", Mock(return_value=video))
        monkeypatch.setattr(
            sut, "has_pending_import_checkpoint", Mock(return_value=has_checkpoint)
        )
        integrity = Mock()
        monkeypatch.setattr(sut, "check_video_media_integrity", integrity)
        with pytest.raises(ValueError, match="different center"):
            sut.VideoImportService()._get_existing_completed_video(ctx)
        integrity.assert_not_called()
        assert ctx.current_video is None

    def test_checkpoint_resume_does_not_copy_or_budget_original_again(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        video = VideoFile(id=7, center=Center(name="test-center"))
        ctx = _context(
            tmp_path / "input.mp4",
            execution_guard=_test_guard,
            mutation_guard=nullcontext,
        )
        ctx.current_video = video
        monkeypatch.setattr(
            sut, "has_pending_import_checkpoint", Mock(return_value=True)
        )
        monkeypatch.setattr(
            sut,
            "create_or_retrieve_video_file",
            Mock(return_value=(video, False, True)),
        )
        monkeypatch.setattr(
            sut,
            "get_or_create_video_state",
            Mock(return_value=VideoState(anonymization_validated=False)),
        )
        copy = Mock(side_effect=AssertionError("checkpoint must not copy source"))
        monkeypatch.setattr(sut, "create_sensitive_copy", copy)
        service = sut.VideoImportService()
        budget = Mock(
            side_effect=AssertionError("checkpoint must not budget fresh encode")
        )
        monkeypatch.setattr(service, "_ensure_pipeline_storage_budget", budget)
        monkeypatch.setattr(
            service, "_anonymize_and_finalize", Mock(return_value=video)
        )
        assert service._run_owned_import(ctx) is video
        copy.assert_not_called()
        budget.assert_not_called()


class TestReanonymizationInputBoundaries:
    def test_rejects_an_explicit_missing_source(self, tmp_path: Path) -> None:
        # Arrange
        video = VideoFile(raw_video_hash="known-video")
        missing_path = tmp_path / "missing.mp4"
        service = sut.VideoImportService()

        # Act / Assert
        with pytest.raises(FileNotFoundError, match="Video file not found"):
            service.reanonymize_existing_video_fenced(
                video, source_path=missing_path, execution_fence=_test_fence()
            )

    def test_resolves_managed_source_when_no_explicit_path_is_given(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        video = VideoFile(raw_video_hash="known-video")
        missing_path = tmp_path / "missing-managed.mp4"
        monkeypatch.setattr(
            sut,
            "local_raw_source_context",
            lambda _video: nullcontext(missing_path),
        )
        service = sut.VideoImportService()

        # Act / Assert
        with pytest.raises(FileNotFoundError, match="Video file not found"):
            service.reanonymize_existing_video_fenced(
                video, execution_fence=_test_fence()
            )


class TestRemainingDependencyBoundaries:
    def test_reports_unavailable_anonymization_dependencies(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Arrange
        module_name = (
            "endoreg_db.import_files.processing.video_processing.video_anonymization"
        )
        monkeypatch.setattr(sut, "VideoAnonymizer", None)
        monkeypatch.setattr(
            sut,
            "settings",
            SimpleNamespace(LX_ANONYMIZER_REQUIRED_NATIVE_CAPABILITIES=()),
        )
        monkeypatch.setitem(sys.modules, module_name, None)

        # Act / Assert
        with pytest.raises(RuntimeError, match="dependencies are unavailable"):
            sut._load_video_anonymizer_class()

    def test_resolves_video_directories_from_environment_paths(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        paths = SimpleNamespace(
            storage=tmp_path / "storage",
            sensitive_video=tmp_path / "storage" / "sensitive_videos",
            transcoding=tmp_path / "transcoding",
            import_video=tmp_path / "import-video",
            locks=tmp_path / "locks",
        )
        from_environment = Mock(return_value=paths)
        monkeypatch.setattr(
            sut,
            "get_runtime_paths",
            from_environment,
        )

        # Act
        results = (
            sut._storage_dir(),
            sut._sensitive_video_dir(),
            sut._video_import_dir(),
            sut.get_runtime_paths().locks,
        )

        # Assert
        assert results == (
            paths.storage,
            paths.sensitive_video,
            paths.import_video,
            paths.locks,
        )
        assert from_environment.call_count == 4

    def test_uses_reported_existing_raw_path(self, tmp_path: Path) -> None:
        # Arrange
        raw_path = tmp_path / "raw.mp4"
        raw_path.write_bytes(b"video")
        video = SimpleNamespace(get_raw_file_path=lambda: raw_path)

        # Act
        with sut.local_raw_source_context(video) as result:
            resolved = result

        # Assert
        assert resolved == raw_path

    def test_uses_fallback_when_raw_path_provider_returns_none(
        self, tmp_path: Path
    ) -> None:
        # Arrange
        fallback = tmp_path / "fallback.mp4"
        video = SimpleNamespace(get_raw_file_path=lambda: None)

        # Act
        with sut.local_raw_source_context(video, fallback_path=fallback) as result:
            resolved = result

        # Assert
        assert resolved == fallback

    def test_execution_ownership_is_optional_for_legacy_context(
        self, tmp_path: Path
    ) -> None:
        # Arrange
        ctx = _context(tmp_path / "input.mp4")

        # Act
        ctx.require_execution_ownership()

        # Assert
        assert ctx.execution_guard is None

    def test_anonymizer_property_accepts_an_explicit_replacement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Arrange
        monkeypatch.setattr(sut, "validate_directories", Mock())
        service = sut.VideoImportService()
        replacement = Mock()

        # Act
        service.anonymizer = replacement

        # Assert
        assert service.anonymizer is replacement


class TestNormalizationExecution:
    @pytest.mark.parametrize(
        ("persisted_video", "has_segments"),
        [(False, False), (True, False), (True, True)],
    )
    def test_normalizes_against_the_validated_source_timeline(
        self,
        persisted_video: bool,
        has_segments: bool,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # Arrange
        output_path = tmp_path / "anonymized.mp4"
        reference_path = tmp_path / "raw.mp4"
        output_path.write_bytes(b"output")
        reference_path.write_bytes(b"reference")
        video = VideoFile(
            id=7 if persisted_video else None,
            raw_video_hash="video",
        )
        if persisted_video:
            monkeypatch.setattr(
                type(video.label_video_segments),
                "exists",
                lambda _manager: has_segments,
            )
        ctx = _context(
            tmp_path / "input.mp4",
            anonymized_path=output_path,
            validated_raw_source_path=reference_path,
        )
        ctx.current_video = video
        timeline = object()
        segments = [object()] if has_segments else []
        evidence = VideoStorageNormalizationEvidence.model_construct(
            profile_name="clinical_h264_bounded_v1"
        )
        probe = Mock(return_value=VideoArtifactProbe.model_construct(timeline=timeline))
        segment_references = Mock(return_value=segments)
        normalize = Mock(return_value=evidence)
        monkeypatch.setattr(sut, "probe_video_artifact", probe)
        monkeypatch.setattr(sut, "segment_timeline_references", segment_references)
        monkeypatch.setattr(
            sut, "_configured_reimport_transcode_quality_mode", lambda: "balanced"
        )
        monkeypatch.setattr(sut, "normalize_video_file", normalize)

        # Act
        sut._normalize_reimport_video_quality(ctx)

        # Assert
        assert ctx.storage_normalization_evidence is evidence
        normalize.assert_called_once_with(
            input_path=output_path,
            reference_path=reference_path,
            quality_mode="balanced",
            segments=segments,
        )
        if has_segments:
            probe.assert_called_once_with(reference_path)
            segment_references.assert_called_once_with(video, timeline=timeline)
        else:
            probe.assert_not_called()
            segment_references.assert_not_called()


class TestImportOrchestration:
    def test_duplicate_streaming_rejects_lost_execution_ownership(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from endoreg_db.import_files.file_storage import state_management

        def reject() -> None:
            raise RuntimeError("import ownership lost")

        ctx = _context(tmp_path / "input.mp4", execution_guard=reject)
        video = VideoFile(id=7, raw_file="raw/source.mp4")
        materialize = Mock()
        monkeypatch.setattr(state_management, "materialize_video_hls", materialize)

        with pytest.raises(RuntimeError, match="import ownership lost"):
            sut.VideoImportService._ensure_duplicate_streaming(ctx, video)

        materialize.assert_not_called()

    @pytest.mark.parametrize("lost_after_staging_cleanup", [False, True])
    def test_duplicate_cleanup_preserves_source_after_ownership_loss(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        lost_after_staging_cleanup: bool,
    ) -> None:
        from endoreg_db.import_files.file_storage import cleanup

        monkeypatch.setattr(cleanup, "staging_cleanup_roots", lambda: (tmp_path,))
        source = tmp_path / "input.mp4"
        source.write_bytes(b"retained source")
        staging = tmp_path / "staging.mp4"
        staging.write_bytes(b"retained staging")
        guard_calls = 0

        def guard() -> None:
            nonlocal guard_calls
            guard_calls += 1
            if guard_calls > int(lost_after_staging_cleanup):
                raise RuntimeError("import ownership lost")

        ctx = _context(
            source,
            original_path=source,
            sensitive_path=staging,
            execution_guard=guard,
        )
        monkeypatch.setattr(sut, "_video_import_dir", lambda: tmp_path)
        monkeypatch.setattr(sut, "validate_directories", Mock())
        service = sut.VideoImportService(anonymizer=Mock())

        with pytest.raises(RuntimeError, match="import ownership lost"):
            service._cleanup_duplicate_staging(ctx)

        assert source.read_bytes() == b"retained source"
        assert staging.exists() is (not lost_after_staging_cleanup)

    @pytest.mark.parametrize("renamed_source", [False, True])
    def test_repeated_completed_import_preserves_external_source_and_skips_heavy_work(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        renamed_source: bool,
    ) -> None:
        # Arrange
        source = tmp_path / "input.mp4"
        source.write_bytes(b"video")
        second_source = tmp_path / "renamed.mp4" if renamed_source else source
        if renamed_source:
            second_source.write_bytes(source.read_bytes())
        video = VideoFile(id=7, raw_video_hash=CONTENT_HASH, raw_file="raw/source.mp4")
        _patch_completed_import_boundaries(monkeypatch, existing_video=video)
        monkeypatch.setattr(sut, "validate_directories", Mock())
        monkeypatch.setattr(
            sut, "_video_import_dir", lambda: tmp_path / "managed-import"
        )
        ensure_hls = Mock()
        budget = Mock()
        stage = Mock()
        create = Mock()
        anonymizer = Mock()
        monkeypatch.setattr(sut, "ensure_video_hls", ensure_hls)
        monkeypatch.setattr(
            sut.VideoImportService, "_ensure_pipeline_storage_budget", budget
        )
        monkeypatch.setattr(sut, "create_sensitive_copy", stage)
        monkeypatch.setattr(sut, "create_or_retrieve_video_file", create)
        service = sut.VideoImportService(anonymizer=anonymizer)

        # Act
        first = service.import_and_anonymize_fenced(
            source, "test-center", "test-processor", execution_fence=_test_fence()
        )
        second = service.import_and_anonymize_fenced(
            second_source,
            "test-center",
            "test-processor",
            execution_fence=_test_fence(),
        )

        # Assert
        assert first is second is video
        assert source.read_bytes() == second_source.read_bytes() == b"video"
        assert ensure_hls.call_args_list == [
            call(video, execution_guard=_test_guard),
            call(video, execution_guard=_test_guard),
        ]
        budget.assert_not_called()
        stage.assert_not_called()
        create.assert_not_called()
        anonymizer.anonymize_video.assert_not_called()

    @pytest.mark.parametrize(
        "error", [OSError("storage unavailable"), RuntimeError("streaming failed")]
    )
    def test_completed_import_streaming_failure_preserves_source_for_redelivery(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        error: Exception,
    ) -> None:
        # Arrange
        source = tmp_path / "input.mp4"
        source.write_bytes(b"video")
        video = VideoFile(id=7, raw_video_hash=CONTENT_HASH, raw_file="raw/source.mp4")
        _patch_completed_import_boundaries(monkeypatch, existing_video=video)
        monkeypatch.setattr(sut, "validate_directories", Mock())
        ensure_hls = Mock(side_effect=[error, None])
        cleanup = Mock()
        anonymizer = Mock()
        monkeypatch.setattr(sut, "ensure_video_hls", ensure_hls)
        monkeypatch.setattr(
            sut.VideoImportService, "_cleanup_duplicate_staging", cleanup
        )
        service = sut.VideoImportService(anonymizer=anonymizer)

        # Act
        with pytest.raises(type(error)) as raised:
            service.import_and_anonymize_fenced(
                source, "test-center", "test-processor", execution_fence=_test_fence()
            )

        # Assert
        assert raised.value is error
        cleanup.assert_not_called()
        assert source.read_bytes() == b"video"

        # Act: redeliver after streaming becomes available.
        result = service.import_and_anonymize_fenced(
            source, "test-center", "test-processor", execution_fence=_test_fence()
        )

        # Assert
        assert result is video
        cleanup.assert_called_once()
        assert ensure_hls.call_args_list == [
            call(video, execution_guard=_test_guard),
            call(video, execution_guard=_test_guard),
        ]
        anonymizer.anonymize_video.assert_not_called()

    def test_rejects_a_missing_source_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        monkeypatch.setattr(sut, "validate_directories", Mock())
        service = sut.VideoImportService(anonymizer=Mock())
        source_path = tmp_path / "missing.mp4"

        # Act / Assert
        with pytest.raises(FileNotFoundError, match="Video file not found"):
            service.import_and_anonymize_fenced(
                source_path,
                "test-center",
                "test-processor",
                execution_fence=_test_fence(),
            )

    def test_returns_newly_anonymized_video_after_all_mutation_checkpoints(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        source_path = tmp_path / "input.mp4"
        sensitive_path = tmp_path / "sensitive.mp4"
        source_path.write_bytes(b"video")
        video = SimpleNamespace(
            raw_video_hash=CONTENT_HASH,
            original_file_name="input.mp4",
            processed_file="",
            state=SimpleNamespace(anonymization_validated=False),
        )
        events: list[str] = []
        _patch_import_boundaries(monkeypatch, tmp_path)
        monkeypatch.setattr(sut, "validate_directories", Mock())
        monkeypatch.setattr(
            sut.VideoImportService,
            "_ensure_pipeline_storage_budget",
            lambda _service, _path: events.append("budget"),
        )
        monkeypatch.setattr(
            sut,
            "create_sensitive_copy",
            lambda _source, _destination, _ctx: sensitive_path,
        )
        monkeypatch.setattr(
            sut,
            "create_or_retrieve_video_file",
            lambda _ctx: (video, None, True),
        )
        monkeypatch.setattr(
            sut, "get_or_create_video_state", lambda _video: events.append("state")
        )
        monkeypatch.setattr(
            sut,
            "mark_instance_processing_started",
            lambda _video, _ctx: events.append("started"),
        )
        monkeypatch.setattr(
            sut,
            "_normalize_reimport_video_quality",
            lambda _ctx: events.append("normalized"),
        )
        monkeypatch.setattr(
            sut, "finalize_video_success", lambda _ctx: events.append("finalized")
        )
        anonymizer = Mock()
        anonymizer.anonymize_video.side_effect = lambda ctx: (
            events.append("anonymized") or ctx
        )
        service = sut.VideoImportService(anonymizer=anonymizer)

        # Act
        result = service.import_and_anonymize_fenced(
            source_path, "test-center", "test-processor", execution_fence=_test_fence()
        )

        # Assert
        assert result is video
        assert events == [
            "budget",
            "state",
            "started",
            "anonymized",
            "normalized",
            "finalized",
        ]

    def test_returns_existing_unfinished_row_when_processing_is_not_needed(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        source_path = tmp_path / "input.mp4"
        source_path.write_bytes(b"video")
        video = SimpleNamespace(
            raw_video_hash=CONTENT_HASH,
            raw_file="raw/source.mp4",
            original_file_name="input.mp4",
            state=SimpleNamespace(anonymization_validated=True),
        )
        _patch_import_boundaries(monkeypatch, tmp_path)
        monkeypatch.setattr(sut, "validate_directories", Mock())
        monkeypatch.setattr(
            sut.VideoImportService,
            "_ensure_pipeline_storage_budget",
            lambda _service, _path: None,
        )
        monkeypatch.setattr(
            sut, "create_sensitive_copy", lambda _source, _destination, _ctx: None
        )
        monkeypatch.setattr(
            sut,
            "create_or_retrieve_video_file",
            lambda _ctx: (video, None, False),
        )
        monkeypatch.setattr(sut, "get_or_create_video_state", lambda _video: None)
        ensure_hls = Mock()
        cleanup = Mock()
        monkeypatch.setattr(sut, "ensure_video_hls", ensure_hls)
        monkeypatch.setattr(
            sut.VideoImportService, "_cleanup_duplicate_staging", cleanup
        )
        service = sut.VideoImportService(anonymizer=Mock())

        # Act
        result = service.import_and_anonymize_fenced(
            source_path, "test-center", "test-processor", execution_fence=_test_fence()
        )

        # Assert
        assert result is video
        ensure_hls.assert_called_once_with(video, execution_guard=_test_guard)
        cleanup.assert_called_once()

    def test_retry_resets_invalid_processing_before_anonymizing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        source_path = tmp_path / "input.mp4"
        source_path.write_bytes(b"video")
        video = SimpleNamespace(
            raw_video_hash=CONTENT_HASH,
            original_file_name="input.mp4",
            processed_file="",
            state=SimpleNamespace(anonymization_validated=False),
        )
        _patch_import_boundaries(monkeypatch, tmp_path)
        monkeypatch.setattr(sut, "validate_directories", Mock())
        monkeypatch.setattr(
            sut.VideoImportService,
            "_ensure_pipeline_storage_budget",
            lambda _service, _path: None,
        )
        monkeypatch.setattr(
            sut, "create_sensitive_copy", lambda _source, _destination, _ctx: None
        )
        create_video = Mock(side_effect=[(video, None, True), (video, None, True)])
        reset_failure = Mock()
        monkeypatch.setattr(sut, "create_or_retrieve_video_file", create_video)
        monkeypatch.setattr(
            sut, "get_or_create_video_state", lambda _video: video.state
        )
        monkeypatch.setattr(sut, "_finalize_video_failure_if_owned", reset_failure)
        monkeypatch.setattr(sut, "mark_instance_processing_started", Mock())
        monkeypatch.setattr(sut, "_normalize_reimport_video_quality", Mock())
        monkeypatch.setattr(sut, "finalize_video_success", Mock())
        anonymizer = Mock()
        anonymizer.anonymize_video.side_effect = lambda ctx: ctx
        service = sut.VideoImportService(anonymizer=anonymizer)

        # Act
        result = service.import_and_anonymize_fenced(
            source_path,
            "test-center",
            "test-processor",
            retry=True,
            execution_fence=_test_fence(),
        )

        # Assert
        assert result is video
        assert create_video.call_count == 2
        reset_failure.assert_called_once()

    def test_failure_history_recovers_state_without_forcing_another_reset(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        from endoreg_db.import_files.file_storage import (
            create_video_file,
            state_management,
        )
        from endoreg_db.models.state.video import VideoState

        source = tmp_path / "failed.mp4"
        source.write_bytes(b"failed source")
        video = VideoFile(raw_video_hash=CONTENT_HASH)
        state = VideoState(processing_error=True)
        monkeypatch.setattr(state, "save", Mock())
        _patch_import_boundaries(monkeypatch, tmp_path)
        monkeypatch.setattr(sut, "validate_directories", Mock())
        monkeypatch.setattr(
            sut.VideoImportService, "_ensure_pipeline_storage_budget", Mock()
        )
        monkeypatch.setattr(sut, "create_sensitive_copy", Mock(return_value=None))
        monkeypatch.setattr(
            create_video_file, "_load_current_video", Mock(return_value=video)
        )
        history_cleanup = Mock()
        monkeypatch.setattr(create_video_file, "finalize_failure", history_cleanup)
        extra_cleanup = Mock()
        monkeypatch.setattr(sut, "_finalize_video_failure_if_owned", extra_cleanup)
        monkeypatch.setattr(sut, "get_or_create_video_state", Mock(return_value=state))
        monkeypatch.setattr(
            state_management, "_ensure_instance_state", Mock(return_value=state)
        )
        monkeypatch.setattr(
            state_management, "require_reusable_video_raw_source", Mock()
        )

        def retrieve(ctx: ImportContext) -> tuple[VideoFile, bool, bool]:
            create_video_file._handle_failure_history(ctx, CONTENT_HASH)
            return video, False, True

        def process(ctx: ImportContext) -> VideoFile:
            assert ctx.retry is True
            assert ctx.force_reprocess is False
            state_management.mark_instance_processing_started(video, ctx)
            return video

        retrieve_mock = Mock(side_effect=retrieve)
        monkeypatch.setattr(sut, "create_or_retrieve_video_file", retrieve_mock)
        service = sut.VideoImportService()
        monkeypatch.setattr(service, "_anonymize_and_finalize", process)
        assert (
            service.import_and_anonymize_fenced(
                source, "test-center", "test-processor", execution_fence=_test_fence()
            )
            is video
        )
        assert state.processing_error is False
        assert state.processing_started is True
        retrieve_mock.assert_called_once()
        history_cleanup.assert_called_once()
        extra_cleanup.assert_not_called()

    def test_state_initialization_failure_prevents_anonymization(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        source_path = tmp_path / "input.mp4"
        source_path.write_bytes(b"video")
        video = SimpleNamespace(
            raw_video_hash=CONTENT_HASH,
            original_file_name="input.mp4",
            state=None,
        )
        _patch_import_boundaries(monkeypatch, tmp_path)
        monkeypatch.setattr(sut, "validate_directories", Mock())
        monkeypatch.setattr(
            sut.VideoImportService,
            "_ensure_pipeline_storage_budget",
            lambda _service, _path: None,
        )
        monkeypatch.setattr(
            sut, "create_sensitive_copy", lambda _source, _destination, _ctx: None
        )
        monkeypatch.setattr(
            sut,
            "create_or_retrieve_video_file",
            lambda _ctx: (video, None, True),
        )
        monkeypatch.setattr(
            sut,
            "get_or_create_video_state",
            Mock(side_effect=ValueError("has no video state")),
        )
        service = sut.VideoImportService(anonymizer=Mock())

        # Act / Assert
        with pytest.raises(ValueError, match="has no video state"):
            service.import_and_anonymize_fenced(
                source_path,
                "test-center",
                "test-processor",
                execution_fence=_test_fence(),
            )

    @pytest.mark.parametrize("ownership_lost", [False, True])
    def test_finalizes_processing_failure_or_propagates_lost_ownership(
        self,
        ownership_lost: bool,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # Arrange
        source_path = tmp_path / "input.mp4"
        source_path.write_bytes(b"video")
        video = SimpleNamespace(
            raw_video_hash=CONTENT_HASH,
            original_file_name="input.mp4",
            processed_file="",
            state=SimpleNamespace(anonymization_validated=False),
        )
        _patch_import_boundaries(monkeypatch, tmp_path)
        monkeypatch.setattr(sut, "validate_directories", Mock())
        monkeypatch.setattr(
            sut.VideoImportService,
            "_ensure_pipeline_storage_budget",
            lambda _service, _path: None,
        )
        monkeypatch.setattr(
            sut, "create_sensitive_copy", lambda _source, _destination, _ctx: None
        )
        monkeypatch.setattr(
            sut,
            "create_or_retrieve_video_file",
            lambda _ctx: (video, None, True),
        )
        monkeypatch.setattr(sut, "get_or_create_video_state", lambda _video: None)
        monkeypatch.setattr(
            sut,
            "mark_instance_processing_started",
            Mock(side_effect=RuntimeError("processing failed")),
        )
        finalizer = Mock()
        if ownership_lost:
            finalizer.side_effect = RuntimeError("lease lost")
        monkeypatch.setattr(sut, "_finalize_video_failure_if_owned", finalizer)
        service = sut.VideoImportService(anonymizer=Mock())

        # Act / Assert
        expected = "lease lost" if ownership_lost else "processing failed"
        with pytest.raises(RuntimeError, match=expected) as exc_info:
            service.import_and_anonymize_fenced(
                source_path,
                "test-center",
                "test-processor",
                execution_fence=_test_fence(),
            )
        finalizer.assert_called_once()
        if ownership_lost:
            assert isinstance(exc_info.value.__cause__, RuntimeError)
            assert str(exc_info.value.__cause__) == "processing failed"


class TestReanonymizationOrchestration:
    @pytest.mark.parametrize("anonymization_fails", [False, True])
    def test_reanonymizes_or_preserves_existing_artifacts_on_failure(
        self,
        anonymization_fails: bool,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # Arrange
        raw_path = tmp_path / "raw.mp4"
        raw_path.write_bytes(b"video")
        video = VideoFile(
            raw_video_hash="video",
            center=Center(name="test-center", center_key="test-center"),
        )
        monkeypatch.setattr(sut, "validate_directories", Mock())
        monkeypatch.setattr(sut, "file_lock", lambda _path: nullcontext())
        monkeypatch.setattr(sut, "content_hash_lock", lambda _hash: nullcontext())
        monkeypatch.setattr(
            sut,
            "get_video_import_context_names",
            lambda _video: ("test-center", "test-processor"),
        )
        monkeypatch.setattr(sut, "mark_instance_processing_started", Mock())
        monkeypatch.setattr(
            sut,
            "prepared_import_artifact",
            lambda ctx, prepare: nullcontext(prepare(ctx)),
        )
        monkeypatch.setattr(sut, "clear_import_checkpoint", Mock())
        normalize = Mock()
        success = Mock()
        failure = Mock()
        monkeypatch.setattr(sut, "_normalize_reimport_video_quality", normalize)
        monkeypatch.setattr(sut, "finalize_video_success", success)
        monkeypatch.setattr(sut, "finalize_failure", failure)
        anonymizer = Mock()
        if anonymization_fails:
            anonymizer.anonymize_video.side_effect = RuntimeError(
                "anonymization failed"
            )
        else:
            anonymizer.anonymize_video.side_effect = lambda ctx: ctx
        service = sut.VideoImportService(anonymizer=anonymizer)

        # Act / Assert
        if anonymization_fails:
            with pytest.raises(RuntimeError, match="anonymization failed"):
                service.reanonymize_existing_video_fenced(
                    video, source_path=raw_path, execution_fence=_test_fence()
                )
            failure.assert_called_once()
            assert failure.call_args.kwargs == {
                "preserve_existing_video_artifacts": True
            }
            normalize.assert_not_called()
            success.assert_not_called()
        else:
            result = service.reanonymize_existing_video_fenced(
                video, source_path=raw_path, execution_fence=_test_fence()
            )
            assert result is video
            normalize.assert_called_once()
            success.assert_called_once()
            failure.assert_not_called()

    def test_reanonymization_initializes_metadata_and_rejects_source_change(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        raw_path = tmp_path / "raw.mp4"
        raw_path.write_bytes(b"video")
        video = VideoFile(
            raw_video_hash="video",
            video_meta_id=1,
            center=Center(name="test-center", center_key="test-center"),
        )

        monkeypatch.setattr(sut, "validate_directories", Mock())
        monkeypatch.setattr(sut, "file_lock", lambda _path: nullcontext())
        monkeypatch.setattr(sut, "content_hash_lock", lambda _hash: nullcontext())
        monkeypatch.setattr(
            sut,
            "get_video_import_context_names",
            lambda _video: ("test-center", "test-processor"),
        )

        def mutate_source(video: VideoFile, *, local_raw_path: Path) -> VideoFile:
            local_raw_path.write_bytes(b"changed source")
            return video

        initialize = Mock(side_effect=mutate_source)
        monkeypatch.setattr(sut, "initialize_video_file", initialize)
        service = sut.VideoImportService(anonymizer=Mock())

        # Act / Assert
        with pytest.raises(RuntimeError, match="changed during VideoMeta extraction"):
            service.reanonymize_existing_video_fenced(
                video, source_path=raw_path, execution_fence=_test_fence()
            )
        initialize.assert_called_once_with(video, local_raw_path=raw_path)


class TestCompletedLookupAndDuplicateCleanup:
    def test_returns_none_without_successful_processing_history(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        ctx = _context(tmp_path / "input.mp4", file_hash=CONTENT_HASH)
        history = Mock(return_value=False)
        monkeypatch.setattr(sut.ProcessingHistory, "has_history_for_hash", history)
        monkeypatch.setattr(sut, "validate_directories", Mock())
        service = sut.VideoImportService(anonymizer=Mock())

        # Act
        result = service._get_existing_completed_video(ctx)

        # Assert
        assert result is None
        history.assert_called_once_with(file_hash=CONTENT_HASH, success=True)

    def test_returns_video_with_successful_history_and_valid_integrity(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        # Arrange
        ctx = _context(tmp_path / "input.mp4", file_hash=CONTENT_HASH)
        video = VideoFile(
            id=7, raw_video_hash=CONTENT_HASH, center=Center(name="test-center")
        )
        monkeypatch.setattr(
            sut.ProcessingHistory, "has_history_for_hash", Mock(return_value=True)
        )
        monkeypatch.setattr(sut, "get_video_by_content_hash", Mock(return_value=video))
        monkeypatch.setattr(
            sut,
            "check_video_media_integrity",
            Mock(
                return_value=MediaIntegrityResult(
                    ok=True,
                    status=MediaIntegrityStatus.OK,
                    reason="",
                    content_hash=CONTENT_HASH,
                    media_pk=7,
                )
            ),
        )
        monkeypatch.setattr(sut, "validate_directories", Mock())
        service = sut.VideoImportService(anonymizer=Mock())

        # Act
        result = service._get_existing_completed_video(ctx)

        # Assert
        assert result is video

    @pytest.mark.parametrize("source_in_import_directory", [False, True])
    def test_cleans_sensitive_and_only_owned_import_source_staging(
        self,
        source_in_import_directory: bool,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        # Arrange
        import_dir = tmp_path / "import"
        other_dir = tmp_path / "other"
        source_path = (
            import_dir if source_in_import_directory else other_dir
        ) / "input.mp4"
        sensitive_path = tmp_path / "sensitive.mp4"
        ctx = _context(
            source_path,
            original_path=source_path,
            sensitive_path=sensitive_path,
        )
        from endoreg_db.import_files.file_storage import cleanup
        from endoreg_db.utils.file_operations import atomic_write_file

        atomic_write_file(destination=source_path, content=[b"source"])
        atomic_write_file(destination=sensitive_path, content=[b"snapshot"])
        monkeypatch.setattr(cleanup, "staging_cleanup_roots", lambda: (tmp_path,))
        monkeypatch.setattr(sut, "_video_import_dir", lambda: import_dir)
        monkeypatch.setattr(sut, "validate_directories", Mock())
        service = sut.VideoImportService(anonymizer=Mock())

        # Act
        service._cleanup_duplicate_staging(ctx)

        # Assert
        assert not sensitive_path.exists()
        assert source_path.exists() is not source_in_import_directory


@pytest.mark.parametrize("field", ["execution_guard", "mutation_guard"])
@pytest.mark.parametrize("value", ["invalid", False, 42])
def test_import_context_rejects_non_callable_guards(
    tmp_path: Path, field: str, value: object
) -> None:
    with pytest.raises(ValidationError, match="callable"):
        _context(tmp_path / "input.mp4", **{field: value})
    ctx = _context(tmp_path / "input.mp4")
    with pytest.raises(ValidationError, match="callable"):
        setattr(ctx, field, value)
    assert getattr(ctx, field) is None


def test_import_context_validates_callback_reassignment(tmp_path: Path) -> None:
    ctx = _context(tmp_path / "input.mp4")
    guard = Mock()
    ctx.execution_guard = guard
    ctx.require_execution_ownership()
    guard.assert_called_once_with()
    ctx.mutation_guard = nullcontext
    with ctx.mutation_guard():
        pass
    ctx.execution_guard = None
    ctx.require_execution_ownership()
    guard.assert_called_once_with()
