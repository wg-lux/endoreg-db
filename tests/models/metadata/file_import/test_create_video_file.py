# pyright: reportPrivateUsage=false, reportUnusedFunction=false
import shutil
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Literal, NoReturn
from uuid import UUID

import pytest
from django.core.files.storage import FileSystemStorage
from lx_dtypes.models.contracts.json_types import JsonObject

import endoreg_db.models.media.video.video_file as video_file_module
from endoreg_db.exceptions import InsufficientStorageError
from endoreg_db.import_files.context.import_context import ImportContext
from endoreg_db.import_files.file_storage import create_video_file
from endoreg_db.models import (
    Center,
    EndoscopyProcessor,
    Frame,
    ImageClassificationAnnotation,
    Label,
)
from endoreg_db.models.hub.upload_job import UploadJob
from endoreg_db.models.hub.upload_job_file import UploadJobFile
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.models.metadata.video_meta import VideoMeta
from endoreg_db.models.state.processing_history import ProcessingHistory
from endoreg_db.schemas.persisted_json import VideoFileMetaPayload
from endoreg_db.schemas.video_storage import VideoStorageNormalizationEvidence
from endoreg_db.services.hub.media_integrity import (
    MediaIntegrityError,
    MediaIntegrityResult,
    MediaIntegrityStatus,
)
from endoreg_db.services.media.state import update_media_state
from endoreg_db.services.video_files import _imports as create_from_file_module
from endoreg_db.services.video_files import imports as video_imports_module
from endoreg_db.services.video_files.state import get_or_create_video_state
from endoreg_db.utils.file_operations import (
    atomic_write_file,
    ensure_directory,
    get_file_hash,
)
from endoreg_db.utils.paths import EndoregPathsModel
from endoreg_db.utils.storage import save_local_file
from tests.helpers.canonical_timestamps import normalization_evidence_fixture


def _configure_storage_layout(
    mock_paths: EndoregPathsModel,
    test_suffix: str,
) -> tuple[Path, Path, Path]:
    """
    Helper: create video test files under the canonical storage contract.

    Tests should stay inside the real protected storage tree and use the same
    storage-relative naming assumptions as runtime code. Do not mutate
    `data_paths` here.
    """
    storage_root = mock_paths.storage
    sensitive_dir = (
        mock_paths.sensitive_video / f"pytest_create_video_file_{test_suffix}"
    )
    transcoding_dir = mock_paths.transcoding / f"pytest_create_video_file_{test_suffix}"

    sensitive_dir.mkdir(parents=True, exist_ok=True)
    transcoding_dir.mkdir(parents=True, exist_ok=True)

    return storage_root, sensitive_dir, transcoding_dir


def _valid_h264_stream_info(_path: Path) -> JsonObject:
    return {"streams": [{"codec_type": "video", "codec_name": "h264"}]}


def _empty_stream_info(_path: Path) -> JsonObject:
    return {"streams": []}


def _copy_profile_candidate(
    *,
    input_path: Path,
    output_path: Path,
    reference_path: Path,
    quality_mode: str,
) -> VideoStorageNormalizationEvidence:
    """Stand in for profile normalization while preserving its typed call contract."""
    assert reference_path == input_path
    assert quality_mode
    shutil.copy2(input_path, output_path)
    return normalization_evidence_fixture(input_path, output_path)


def _center_and_processor_names() -> tuple[str, str]:
    center = Center.objects.first()
    processor = EndoscopyProcessor.objects.first()
    assert center is not None
    assert processor is not None
    return center.name, processor.name


@pytest.fixture(autouse=True)
def _patch_video_initialize(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    For these tests we don't care about ffprobe/OpenCV/frames.

    Patch VideoFile.initialize to be a no-op so that create_from_file_initialized
    doesn't try to read real video specs from our dummy MP4 bytes.
    """

    def fake_initialize(self: VideoFile) -> VideoFile:
        # just return self without touching metadata / frames
        return self

    def fake_initialize_video_file(
        video: VideoFile, *, local_raw_path: Path | None = None
    ) -> VideoFile:
        return video

    monkeypatch.setattr(
        video_file_module.VideoFile,
        "initialize",
        fake_initialize,
        raising=True,
    )
    # create_from_file_initialized calls the service directly, not the model method.
    monkeypatch.setattr(
        video_imports_module,
        "initialize_video_file",
        fake_initialize_video_file,
        raising=True,
    )


@pytest.fixture(autouse=True)
def _patch_video_stream_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        create_from_file_module,
        "get_stream_info",
        _valid_h264_stream_info,
        raising=True,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("duplicate_names", [False, True])
def test_create_from_file_happy_path(
    mock_storage: EndoregPathsModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_db_data: None,
    duplicate_names: bool,
) -> None:
    """
    Happy path: new VideoFile is created, file is stored under the configured
    sensitive_video directory, and get_raw_file_path() returns a regular file.
    """
    # --- Arrange: fake storage layout ---------------------------------------
    _storage_root, _sensitive_dir, transcoding_dir = _configure_storage_layout(
        mock_storage, "happy"
    )

    # Patch the runtime resolver in the module that actually uses it
    monkeypatch.setattr(
        create_from_file_module,
        "get_runtime_paths",
        lambda: mock_storage.model_copy(update={"transcoding": transcoding_dir}),
        raising=True,
    )

    monkeypatch.setattr(
        create_from_file_module,
        "ensure_video_file_profile",
        _copy_profile_candidate,
        raising=True,
    )

    # --- Arrange: dummy input video -----------------------------------------
    import_dir = tmp_path / "import"
    import_dir.mkdir(parents=True, exist_ok=True)
    src_file = import_dir / "test_small_intestine.mp4"
    src_file.write_bytes(
        b"\x00\x00\x00\x20ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 1000
    )

    center_name, processor_name = _center_and_processor_names()
    selected_center = Center.objects.get(name=center_name)
    if duplicate_names:
        Center.objects.create(name=center_name, center_key="other-import-center")

    ctx = ImportContext(
        file_path=src_file,
        center_name=center_name,
        center_key=str(selected_center.center_key) if duplicate_names else None,
        processor_name=processor_name,
        original_path=Path(src_file),
    )

    # --- Act ----------------------------------------------------------------
    video, created, needs_processing = create_video_file.create_or_retrieve_video_file(
        ctx
    )
    # --- Assert -------------------------------------------------------------
    assert needs_processing is True
    assert created is False
    assert video.pk is not None
    assert video.center_id == selected_center.pk
    assert isinstance(video.get_raw_file_path(), Path)
    raw_path = video.get_raw_file_path()
    assert raw_path is not None
    assert raw_path.exists()
    assert raw_path.is_file()
    assert video.raw_video_hash == get_file_hash(raw_path)
    video.refresh_from_db()
    history = VideoFileMetaPayload.model_validate(video.meta).canonical_timeline_history
    assert history is not None and len(history) == 1
    assert history[0].artifact_kind == "raw"
    assert history[0].before.content_hash == get_file_hash(src_file)
    assert history[0].after.content_hash == get_file_hash(raw_path)


@pytest.mark.django_db
def test_create_from_file_duplicate_with_existing_file(
    mock_storage: EndoregPathsModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_db_data: None,
) -> None:
    """
    When a VideoFile with the same hash already exists *and* its raw file exists,
    create_or_retrieve_video_file should return the existing instance and not
    create a new one.
    """
    _storage_root, _sensitive_dir, transcoding_dir = _configure_storage_layout(
        mock_storage, "dup_existing"
    )

    monkeypatch.setattr(
        create_from_file_module,
        "get_runtime_paths",
        lambda: mock_storage.model_copy(update={"transcoding": transcoding_dir}),
        raising=True,
    )

    monkeypatch.setattr(
        create_from_file_module,
        "ensure_video_file_profile",
        _copy_profile_candidate,
        raising=True,
    )

    import_dir = tmp_path / "import"
    import_dir.mkdir(parents=True, exist_ok=True)
    src_file = import_dir / "test_dup.mp4"
    src_file.write_bytes(
        b"\x00\x00\x00\x20ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 1000
    )

    center_name, processor_name = _center_and_processor_names()

    ctx = ImportContext(
        file_path=src_file,
        center_name=center_name,
        processor_name=processor_name,
    )

    # First call: creates the object
    v1, processed1, needs_processing1 = create_video_file.create_or_retrieve_video_file(
        ctx
    )
    assert processed1 is False
    assert needs_processing1 is True

    raw1 = v1.get_raw_file_path()
    assert raw1 is not None
    assert raw1.exists()

    processed_src = import_dir / "processed_test_dup.mp4"
    processed_src.write_bytes(b"processed-duplicate-video")
    processed_hash = get_file_hash(processed_src)
    save_local_file(
        v1.processed_file,
        processed_src,
        name=f"{processed_hash}.mp4",
        save=False,
    )
    v1.processed_video_hash = processed_hash
    v1.save(update_fields=["processed_file", "processed_video_hash"])
    v1.get_or_create_state().mark_anonymization_validated()

    # Second call: should reuse existing instance
    ctx2 = ImportContext(
        file_path=src_file,
        center_name=center_name,
        processor_name="different-requested-processor",
    )
    assert isinstance(ctx.file_hash, str)
    ph = ProcessingHistory().get_or_create_for_hash(
        file_hash=ctx.file_hash,
        success=True,  # Simulate successful processing
    )
    v2, processed2, needs_processing2 = create_video_file.create_or_retrieve_video_file(
        ctx2
    )

    assert ph.has_history_for_hash(file_hash=ctx.file_hash)

    assert processed2 is True
    assert needs_processing2 is False

    assert v2.pk == v1.pk
    assert ctx2.processor_name == processor_name


@pytest.mark.parametrize("force_reprocess", [False, True])
def test_completed_video_without_processor_only_allows_reuse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    force_reprocess: bool,
) -> None:
    video = VideoFile(
        raw_video_hash="completed-content",
        raw_file="retained.mp4",
        center=Center(name="existing-center"),
    )
    ctx = ImportContext(
        file_path=tmp_path / "reimport.mp4",
        center_name="existing-center",
        processor_name="different-requested-processor",
        current_video=video,
        force_reprocess=force_reprocess,
    )

    def completed_integrity(
        _video: VideoFile, *, content_hash: str
    ) -> MediaIntegrityResult:
        assert _video is video
        return MediaIntegrityResult(
            ok=True,
            status=MediaIntegrityStatus.OK,
            reason="Completed video",
            content_hash=content_hash,
        )

    monkeypatch.setattr(
        create_video_file, "check_video_media_integrity", completed_integrity
    )
    if force_reprocess:
        with pytest.raises(ValueError, match="no canonical import processor"):
            create_video_file._handle_success_history(ctx, "completed-content")
    else:
        decision = create_video_file._handle_success_history(ctx, "completed-content")
        assert decision.can_short_circuit
        assert not decision.needs_processing


@pytest.mark.parametrize("from_context", [False, True])
@pytest.mark.parametrize("processor_source", ["direct", "legacy", "missing"])
def test_reused_video_binds_canonical_processor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    from_context: bool,
    processor_source: str,
) -> None:
    canonical = EndoscopyProcessor(name="canonical-processor")
    video = VideoFile(raw_video_hash="existing-content")
    if processor_source == "direct":
        video.processor = canonical
        video.video_meta = VideoMeta(
            processor=EndoscopyProcessor(name="outdated-metadata-processor")
        )
    elif processor_source == "legacy":
        video.video_meta = VideoMeta(processor=canonical)
    ctx = ImportContext(
        file_path=tmp_path / "reimport.mp4",
        center_name="existing-center",
        processor_name="different-requested-processor",
        current_video=video if from_context else None,
    )

    def reusable_source(_video: VideoFile) -> None:
        assert _video is video

    def existing_video(**_kwargs: object) -> VideoFile:
        return video

    def existing_center(
        _video: VideoFile, center_name: str, *, center_key: str | None = None
    ) -> SimpleNamespace:
        assert _video is video
        assert center_key == ctx.center_key
        return SimpleNamespace(name=center_name)

    monkeypatch.setattr(
        create_video_file, "require_reusable_video_raw_source", reusable_source
    )
    monkeypatch.setattr(VideoFile, "create_from_file_initialized", existing_video)
    monkeypatch.setattr(
        create_video_file,
        "ensure_center",
        existing_center,
    )

    if processor_source == "missing":
        with pytest.raises(ValueError, match="no canonical import processor"):
            create_video_file._get_or_create_video_instance(
                ctx, file_path=ctx.file_path, file_hash="existing-content"
            )
        assert ctx.processor_name == "different-requested-processor"
    else:
        selected = create_video_file._get_or_create_video_instance(
            ctx, file_path=ctx.file_path, file_hash="existing-content"
        )
        assert selected is video
        assert ctx.processor_name == canonical.name


def test_create_or_retrieve_success_history_unusable_processed_file_needs_processing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from endoreg_db.services.hub.media_integrity import (
        MediaIntegrityResult,
        MediaIntegrityStatus,
    )

    source_path = tmp_path / "import" / "stale-success.mp4"
    sensitive_path = tmp_path / "sensitive" / "stale-success.mp4"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    sensitive_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"source-video")
    sensitive_path.write_bytes(b"sensitive-video")

    ctx = ImportContext(
        file_path=source_path,
        center_name="university_hospital_wuerzburg",
        processor_name="olympus_cv_1500",
    )
    ctx.sensitive_path = sensitive_path
    ctx.file_hash = get_file_hash(source_path)

    assert isinstance(ctx.file_hash, str)
    video = video_file_module.VideoFile(
        raw_video_hash=ctx.file_hash,
        center=Center(name=ctx.center_name),
        processor=EndoscopyProcessor(name="olympus_cv_1500"),
    )
    video.pk = 1
    video.raw_file.storage = FileSystemStorage(location=tmp_path)
    video.raw_file.name = "import/stale-success.mp4"

    integrity_result = MediaIntegrityResult(
        ok=False,
        status=MediaIntegrityStatus.ARTIFACT_MISSING,
        reason="Required video artifact(s) are not usable: processed_file.",
        content_hash=ctx.file_hash,
        media_pk=1,
        missing_artifacts=("processed_file",),
    )

    def fake_has_success_history(*, file_hash: str, success: bool) -> bool:
        return bool(file_hash) and success

    def forbid_success_history_downgrade(*, file_hash: str, success: bool) -> NoReturn:
        raise AssertionError(
            f"self-heal reimport must not downgrade successful history for {file_hash}"
            f" with success={success}"
        )

    def fake_get_video_by_content_hash(file_hash: str) -> VideoFile:
        assert file_hash == ctx.file_hash
        return video

    def fake_check_video_media_integrity(
        _video: VideoFile,
        *,
        content_hash: str,
    ) -> MediaIntegrityResult:
        assert content_hash == ctx.file_hash
        return integrity_result

    monkeypatch.setattr(
        create_video_file.ProcessingHistory,
        "has_history_for_hash",
        staticmethod(fake_has_success_history),
        raising=True,
    )
    monkeypatch.setattr(
        create_video_file.ProcessingHistory,
        "get_or_create_for_hash",
        staticmethod(forbid_success_history_downgrade),
        raising=True,
    )
    monkeypatch.setattr(
        create_video_file,
        "get_video_by_content_hash",
        fake_get_video_by_content_hash,
        raising=True,
    )
    monkeypatch.setattr(
        create_video_file,
        "check_video_media_integrity",
        fake_check_video_media_integrity,
        raising=True,
    )

    result, processed, needs_processing = (
        create_video_file.create_or_retrieve_video_file(ctx)
    )

    assert result is video
    assert processed is False
    assert needs_processing is True
    assert ctx.current_video is video


@pytest.mark.parametrize("history_success", [False, True])
def test_create_or_retrieve_history_missing_video_imports_fresh(
    history_success: bool,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    source_path = tmp_path / "import" / "failed-before-video-save.mp4"
    sensitive_path = tmp_path / "sensitive" / "failed-before-video-save.mp4"
    source_path.parent.mkdir(parents=True, exist_ok=True)
    sensitive_path.parent.mkdir(parents=True, exist_ok=True)
    source_path.write_bytes(b"source-video")
    sensitive_path.write_bytes(b"sensitive-video")

    ctx = ImportContext(
        file_path=source_path,
        center_name="university_hospital_wuerzburg",
        processor_name="olympus_cv_1500",
    )
    ctx.sensitive_path = sensitive_path
    ctx.file_hash = get_file_hash(source_path)

    assert isinstance(ctx.file_hash, str)
    captured_file_paths: list[Path] = []
    captured_video_hashes: list[str] = []
    captured_history: list[dict[str, str | bool]] = []
    created_video = video_file_module.VideoFile(
        raw_video_hash=ctx.file_hash,
        processor=EndoscopyProcessor(name="olympus_cv_1500"),
    )
    created_video.pk = 2

    def fake_has_history_for_hash(*, file_hash: str, success: bool) -> bool:
        assert file_hash == ctx.file_hash
        return success is history_success

    def fake_get_video_by_content_hash(file_hash: str) -> NoReturn:
        assert file_hash == ctx.file_hash
        raise video_file_module.VideoFile.DoesNotExist

    def fake_create_from_file_initialized(
        file_path: str | Path,
        center_name: str,
        processor_name: str,
        raw_video_hash: str,
        save_video_file: bool = True,
        initialize: bool = True,
        *,
        center_key: str | None = None,
    ) -> VideoFile:
        assert center_key == ctx.center_key
        assert center_name == ctx.center_name
        assert processor_name == ctx.processor_name
        assert save_video_file is True
        assert initialize is True
        captured_file_paths.append(Path(file_path))
        captured_video_hashes.append(raw_video_hash)
        return created_video

    def fake_get_or_create_for_hash(
        *,
        file_hash: str,
        success: bool,
    ) -> ProcessingHistory:
        captured_history.append({"file_hash": file_hash, "success": success})
        return ProcessingHistory(file_hash=file_hash, success=success)

    def fail_finalize_failure(_ctx: ImportContext) -> NoReturn:
        raise AssertionError("missing VideoFile failure history cannot finalize files")

    def fake_ensure_center(
        _video: VideoFile, center_name: str, *, center_key: str | None = None
    ) -> SimpleNamespace:
        assert center_key == ctx.center_key
        return SimpleNamespace(name=center_name)

    monkeypatch.setattr(
        create_video_file.ProcessingHistory,
        "has_history_for_hash",
        staticmethod(fake_has_history_for_hash),
        raising=True,
    )
    monkeypatch.setattr(
        create_video_file.ProcessingHistory,
        "get_or_create_for_hash",
        staticmethod(fake_get_or_create_for_hash),
        raising=True,
    )
    monkeypatch.setattr(
        create_video_file,
        "get_video_by_content_hash",
        fake_get_video_by_content_hash,
        raising=True,
    )
    monkeypatch.setattr(
        create_video_file,
        "finalize_failure",
        fail_finalize_failure,
        raising=True,
    )
    monkeypatch.setattr(
        video_file_module.VideoFile,
        "create_from_file_initialized",
        staticmethod(fake_create_from_file_initialized),
        raising=True,
    )
    monkeypatch.setattr(
        create_video_file,
        "ensure_center",
        fake_ensure_center,
        raising=True,
    )

    result, processed, needs_processing = (
        create_video_file.create_or_retrieve_video_file(ctx)
    )

    assert result is created_video
    assert ctx.current_video is created_video
    assert captured_file_paths == [sensitive_path]
    assert captured_video_hashes == [ctx.file_hash]
    assert captured_history == (
        [] if history_success else [{"file_hash": ctx.file_hash, "success": False}]
    )
    assert processed is False
    assert needs_processing is True


@pytest.mark.django_db
def test_create_from_file_duplicate_with_missing_file_requires_reconciliation_without_success_history(
    mock_storage: EndoregPathsModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_db_data: None,
) -> None:
    """
    A failed history does not authorize resetting an existing record whose raw
    source is missing.
    """
    _storage_root, _sensitive_dir, transcoding_dir = _configure_storage_layout(
        mock_storage, "dup_orphan"
    )

    monkeypatch.setattr(
        create_from_file_module,
        "get_runtime_paths",
        lambda: mock_storage.model_copy(update={"transcoding": transcoding_dir}),
        raising=True,
    )

    monkeypatch.setattr(
        create_from_file_module,
        "ensure_video_file_profile",
        _copy_profile_candidate,
        raising=True,
    )

    import_dir = tmp_path / "import"
    import_dir.mkdir(parents=True, exist_ok=True)
    src_file = import_dir / "test_orphan.mp4"
    src_file.write_bytes(
        b"\x00\x00\x00\x20ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 1000
    )

    center_name, processor_name = _center_and_processor_names()

    ctx = ImportContext(
        file_path=src_file,
        center_name=center_name,
        processor_name=processor_name,
        original_path=Path(src_file),
    )

    # First create
    orphan, processed1, needs_processing1 = (
        create_video_file.create_or_retrieve_video_file(ctx)
    )
    assert processed1 is False
    assert needs_processing1 is True
    orphan_pk = orphan.pk
    raw_path = orphan.get_raw_file_path()
    assert raw_path is not None
    assert raw_path.exists()

    # Simulate missing file on disk
    raw_path.unlink()
    assert not raw_path.exists()

    ctx2 = ImportContext(
        file_path=src_file,
        center_name=center_name,
        processor_name=processor_name,
    )
    before = VideoFile.objects.values().get(pk=orphan_pk)
    with pytest.raises(MediaIntegrityError, match="manual reconciliation"):
        create_video_file.create_or_retrieve_video_file(ctx2)

    assert VideoFile.objects.values().get(pk=orphan_pk) == before
    assert src_file.exists()


@pytest.mark.django_db
@pytest.mark.parametrize("entrypoint", ["direct", "create", "context"])
@pytest.mark.parametrize("history", [None, False, True])
@pytest.mark.parametrize("raw_source", ["blank", "missing", "unreadable"])
def test_duplicate_with_unusable_raw_source_preserves_human_work(
    mock_storage: EndoregPathsModel,
    monkeypatch: pytest.MonkeyPatch,
    entrypoint: Literal["direct", "create", "context"],
    history: bool | None,
    raw_source: Literal["blank", "missing", "unreadable"],
) -> None:
    source = mock_storage.sensitive_video / "renamed-incoming.mp4"
    source_bytes = b"synthetic incoming source for duplicate reconciliation"
    atomic_write_file(destination=source, content=(source_bytes,))
    source_hash = get_file_hash(source)
    center = Center.objects.create(name="duplicate-source-center")
    processor = EndoscopyProcessor.objects.create(name="duplicate-source-processor")
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=source_hash,
        original_file_name="original-recording.mp4",
        raw_file="" if raw_source == "blank" else "raw_videos/unavailable.mp4",
    )
    if raw_source == "unreadable":
        # An existing directory is an unambiguous unreadable media artifact,
        # including with this module's filesystem-backed storage fixture.
        ensure_directory(Path(video.raw_file.path))
    save_local_file(video.processed_file, source, name="retained-master.mp4", save=True)
    master_path = Path(video.processed_file.path)
    master_bytes = master_path.read_bytes()
    state = get_or_create_video_state(video)
    update_media_state(state, changes={"anonymization_validated": True})
    frame = Frame.objects.create(
        video=video, frame_number=7, timestamp=0.28, relative_path="7.jpg"
    )
    annotation = ImageClassificationAnnotation.objects.create(
        frame=frame,
        label=Label.objects.create(name="reconciliation-regression"),
        value=True,
        float_value=0.75,
        annotator="human-reviewer",
    )
    if history is not None:
        ProcessingHistory.get_or_create_for_hash(file_hash=source_hash, success=history)
    video_before = VideoFile.objects.values().get(pk=video.pk)
    state_before = type(state).objects.values().get(pk=state.pk)
    frame_before = Frame.objects.values().get(pk=frame.pk)
    annotation_before = ImageClassificationAnnotation.objects.values().get(
        pk=annotation.pk
    )
    history_before = list(
        ProcessingHistory.objects.filter(file_hash=source_hash).values()
    )

    def reject_staging(**_kwargs: object) -> NoReturn:
        pytest.fail("duplicate conflict must be detected before normalization")

    monkeypatch.setattr(
        create_from_file_module, "_prepare_import_staging", reject_staging
    )
    for _attempt in range(2):
        ctx = ImportContext(
            file_path=source,
            center_name=center.name,
            processor_name=processor.name,
            file_hash=source_hash,
            current_video=video if entrypoint == "context" else None,
        )
        with pytest.raises(MediaIntegrityError) as raised:
            if entrypoint == "direct":
                create_from_file_module._create_from_file(
                    VideoFile, source, center.name, processor.name, source_hash
                )
            else:
                create_video_file.create_or_retrieve_video_file(ctx)

        assert raised.value.result.status == (
            MediaIntegrityStatus.ARTIFACT_UNREADABLE
            if raw_source == "unreadable"
            else MediaIntegrityStatus.ARTIFACT_MISSING
        )
        assert raised.value.result.media_pk == video.pk
        assert raised.value.result.missing_artifacts == ("raw_file",)
        assert VideoFile.objects.values().get(pk=video.pk) == video_before
        assert type(state).objects.values().get(pk=state.pk) == state_before
        assert Frame.objects.values().get(pk=frame.pk) == frame_before
        assert (
            ImageClassificationAnnotation.objects.values().get(pk=annotation.pk)
            == annotation_before
        )
        assert (
            list(ProcessingHistory.objects.filter(file_hash=source_hash).values())
            == history_before
        )
        assert VideoFile.objects.filter(raw_video_hash=source_hash).count() == 1
        assert source.read_bytes() == source_bytes
        assert master_path.read_bytes() == master_bytes


def test_check_storage_capacity_raises_on_insufficient_space(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Unit-test check_storage_capacity in isolation by faking disk_usage.
    """
    src_file = tmp_path / "video.mp4"
    src_file.write_bytes(b"0" * 1024)  # 1 KiB

    class FakeUsage:
        total: int
        used: int
        free: int

        def __init__(self, free: int) -> None:
            self.total = 10 * 1024
            self.used = 0
            self.free = free

    def fake_disk_usage(_path: str | Path) -> FakeUsage:
        return FakeUsage(free=100)

    # Make free space smaller than required_space
    monkeypatch.setattr(
        shutil,
        "disk_usage",
        fake_disk_usage,  # ridiculously small
        raising=True,
    )

    # Call the function where it actually lives
    with pytest.raises(InsufficientStorageError):
        create_from_file_module.check_storage_capacity(src_file, tmp_path)


@pytest.mark.django_db
def test_create_from_file_uses_unique_standardization_temp_paths(
    mock_storage: EndoregPathsModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_db_data: None,
) -> None:
    _storage_root, _sensitive_dir, transcoding_dir = _configure_storage_layout(
        mock_storage, "unique_temp_paths"
    )
    monkeypatch.setattr(
        create_from_file_module,
        "get_runtime_paths",
        lambda: mock_storage.model_copy(update={"transcoding": transcoding_dir}),
        raising=True,
    )

    captured_output_paths: list[Path] = []

    def failing_normalization(
        *,
        input_path: Path,
        output_path: Path,
        reference_path: Path,
        quality_mode: str,
    ) -> NoReturn:
        del input_path, reference_path, quality_mode
        captured_output_paths.append(output_path)
        raise RuntimeError("transcode failed before output promotion")

    monkeypatch.setattr(
        create_from_file_module,
        "ensure_video_file_profile",
        failing_normalization,
        raising=True,
    )

    src_file = tmp_path / "same-hash.mp4"
    src_file.write_bytes(b"same video bytes")
    expected_hash = get_file_hash(src_file)
    center_name, processor_name = _center_and_processor_names()

    for _attempt in range(2):
        ctx = ImportContext(
            file_path=src_file,
            center_name=center_name,
            processor_name=processor_name,
        )
        with pytest.raises(RuntimeError, match="Video standardization failed"):
            create_video_file.create_or_retrieve_video_file(ctx)

    assert len(captured_output_paths) == 2
    assert captured_output_paths[0] != captured_output_paths[1]
    actual_transcoding_dir = captured_output_paths[0].parent
    assert all(path.parent == actual_transcoding_dir for path in captured_output_paths)
    assert all(
        path.name.startswith(f"{expected_hash}.")
        and path.name.endswith(f".part{src_file.suffix}")
        for path in captured_output_paths
    )
    assert not (
        actual_transcoding_dir / f"{expected_hash}.part{src_file.suffix}"
    ).exists()


def test_verify_completed_file_rejects_non_video_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    invalid_video = tmp_path / "invalid.mp4"
    invalid_video.write_bytes(b"not a real mp4")

    monkeypatch.setattr(
        create_from_file_module,
        "get_stream_info",
        _empty_stream_info,
        raising=True,
    )

    with pytest.raises(RuntimeError, match="no readable video stream"):
        create_from_file_module._verify_completed_file(invalid_video)


def test_create_or_retrieve_prefers_sensitive_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    The managed sensitive copy is the source of truth for VideoFile creation.
    """
    original_path = tmp_path / "import" / "watcher.mp4"
    sensitive_path = tmp_path / "sensitive" / "watcher.mp4"
    original_path.parent.mkdir(parents=True, exist_ok=True)
    sensitive_path.parent.mkdir(parents=True, exist_ok=True)
    original_path.write_bytes(b"original")
    sensitive_path.write_bytes(b"sensitive")

    ctx = ImportContext(
        file_path=original_path,
        center_name="university_hospital_wuerzburg",
        processor_name="olympus_cv_1500",
    )
    ctx.sensitive_path = sensitive_path
    ctx.file_hash = "hash-from-sensitive-copy"

    captured_file_paths: list[Path] = []
    created_video = video_file_module.VideoFile(
        raw_video_hash=ctx.file_hash,
        processor=EndoscopyProcessor(name="olympus_cv_1500"),
    )
    created_video.pk = 1

    def fake_has_history_for_hash(*, file_hash: str, success: bool) -> bool:
        assert file_hash == ctx.file_hash
        assert isinstance(success, bool)
        return False

    def fake_get_or_create_for_hash(
        *,
        file_hash: str,
        success: bool,
    ) -> ProcessingHistory:
        return ProcessingHistory(file_hash=file_hash, success=success)

    def fake_create_from_file_initialized(
        file_path: str | Path,
        center_name: str,
        processor_name: str,
        raw_video_hash: str,
        save_video_file: bool = True,
        initialize: bool = True,
        *,
        center_key: str | None = None,
    ) -> VideoFile:
        assert center_key == ctx.center_key
        assert center_name == ctx.center_name
        assert processor_name == ctx.processor_name
        assert raw_video_hash == ctx.file_hash
        assert save_video_file is True
        assert initialize is True
        captured_file_paths.append(Path(file_path))
        return created_video

    def fake_ensure_center(
        _video: VideoFile, center_name: str, *, center_key: str | None = None
    ) -> SimpleNamespace:
        assert center_key == ctx.center_key
        return SimpleNamespace(name=center_name)

    monkeypatch.setattr(
        create_video_file.ProcessingHistory,
        "has_history_for_hash",
        staticmethod(fake_has_history_for_hash),
        raising=True,
    )
    monkeypatch.setattr(
        create_video_file.ProcessingHistory,
        "get_or_create_for_hash",
        staticmethod(fake_get_or_create_for_hash),
        raising=True,
    )

    monkeypatch.setattr(
        video_file_module.VideoFile,
        "create_from_file_initialized",
        staticmethod(fake_create_from_file_initialized),
        raising=True,
    )
    monkeypatch.setattr(
        create_video_file,
        "ensure_center",
        fake_ensure_center,
        raising=True,
    )

    video, processed, needs_processing = (
        create_video_file.create_or_retrieve_video_file(ctx)
    )

    assert captured_file_paths == [sensitive_path]
    assert video.pk == 1
    assert processed is False
    assert needs_processing is True


@pytest.mark.django_db
def test_create_from_file_transcoding_failure_fails_closed(
    mock_storage: EndoregPathsModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_db_data: None,
) -> None:
    """
    If standardization fails, the raw import must fail closed and not commit a
    canonical managed raw file.
    """
    _storage_root, sensitive_dir, transcoding_dir = _configure_storage_layout(
        mock_storage, "transcode_fallback"
    )

    monkeypatch.setattr(
        create_from_file_module,
        "get_runtime_paths",
        lambda: mock_storage.model_copy(update={"transcoding": transcoding_dir}),
        raising=True,
    )

    def failing_normalization(
        *,
        input_path: Path,
        output_path: Path,
        reference_path: Path,
        quality_mode: str,
    ) -> NoReturn:
        del input_path, output_path, reference_path, quality_mode
        raise RuntimeError("ffmpeg died horribly")

    monkeypatch.setattr(
        create_from_file_module,
        "ensure_video_file_profile",
        failing_normalization,
        raising=True,
    )

    import_dir = tmp_path / "import"
    import_dir.mkdir(parents=True, exist_ok=True)
    src_file = import_dir / "test_fail.mp4"
    src_file.write_bytes(
        b"\x00\x00\x00\x20ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 1000
    )

    center_name, processor_name = _center_and_processor_names()

    ctx = ImportContext(
        file_path=src_file,
        center_name=center_name,
        processor_name=processor_name,
        original_path=Path(src_file),
    )

    expected_hash = get_file_hash(src_file)
    expected_final_path = sensitive_dir / f"{expected_hash}{src_file.suffix}"

    with pytest.raises(RuntimeError, match="Video standardization failed"):
        create_video_file.create_or_retrieve_video_file(ctx)

    assert not video_file_module.VideoFile.objects.filter(
        raw_video_hash=expected_hash
    ).exists()
    assert not expected_final_path.exists()
    assert not list(transcoding_dir.glob(f"{expected_hash}.*.part{src_file.suffix}"))


@pytest.mark.django_db
def test_create_from_file_transcoding_failure_is_retry_safe(
    mock_storage: EndoregPathsModel,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_db_data: None,
) -> None:
    """
    A failed standardization attempt must leave no canonical residue so a later
    retry can succeed idempotently with the same content hash.
    """
    _storage_root, sensitive_dir, transcoding_dir = _configure_storage_layout(
        mock_storage, "transcode_retry_safe"
    )

    monkeypatch.setattr(
        create_from_file_module,
        "get_runtime_paths",
        lambda: mock_storage.model_copy(update={"transcoding": transcoding_dir}),
        raising=True,
    )

    call_count = {"count": 0}

    def flaky_normalization(
        *,
        input_path: Path,
        output_path: Path,
        reference_path: Path,
        quality_mode: str,
    ) -> VideoStorageNormalizationEvidence:
        assert reference_path == input_path
        assert quality_mode
        call_count["count"] += 1
        if call_count["count"] == 1:
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_bytes(b"partial-output")
            raise RuntimeError("first transcode attempt failed")
        shutil.copy2(input_path, output_path)
        return normalization_evidence_fixture(input_path, output_path)

    monkeypatch.setattr(
        create_from_file_module,
        "ensure_video_file_profile",
        flaky_normalization,
        raising=True,
    )

    import_dir = tmp_path / "import"
    import_dir.mkdir(parents=True, exist_ok=True)
    src_file = import_dir / "test_retry_safe.mp4"
    src_file.write_bytes(
        b"\x00\x00\x00\x20ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 1000
    )

    center_name, processor_name = _center_and_processor_names()
    expected_hash = get_file_hash(src_file)
    expected_final_path = sensitive_dir / f"{expected_hash}{src_file.suffix}"

    first_ctx = ImportContext(
        file_path=src_file,
        center_name=center_name,
        processor_name=processor_name,
        original_path=Path(src_file),
    )

    with pytest.raises(RuntimeError, match="Video standardization failed"):
        create_video_file.create_or_retrieve_video_file(first_ctx)

    assert not video_file_module.VideoFile.objects.filter(
        raw_video_hash=expected_hash
    ).exists()
    assert not expected_final_path.exists()
    assert not list(transcoding_dir.glob(f"{expected_hash}.*.part{src_file.suffix}"))

    second_ctx = ImportContext(
        file_path=src_file,
        center_name=center_name,
        processor_name=processor_name,
        original_path=Path(src_file),
    )
    video, processed, needs_processing = (
        create_video_file.create_or_retrieve_video_file(second_ctx)
    )

    raw_path = video.get_raw_file_path()
    assert video.raw_video_hash == expected_hash
    assert raw_path is not None
    assert raw_path.exists()
    assert processed is False
    assert needs_processing is True
    assert call_count["count"] == 2


@pytest.fixture
def encrypted_raw_storage(mock_storage: EndoregPathsModel) -> Iterator[None]:
    from django.db.models import FileField

    from endoreg_db.utils.encryption.encrypted import EncryptedStorage

    raw_field = VideoFile._meta.get_field("raw_file")
    assert isinstance(raw_field, FileField)
    previous_storage = raw_field.storage
    raw_field.storage = EncryptedStorage(
        location=mock_storage.storage, master_key=b"a" * 32
    )
    try:
        yield
    finally:
        raw_field.storage = previous_storage


@pytest.mark.django_db
@pytest.mark.parametrize("published_before_failure", [False, True])
def test_raw_candidate_is_owned_before_database_publication_failure(
    mock_storage: EndoregPathsModel,
    encrypted_raw_storage: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    published_before_failure: bool,
) -> None:
    from endoreg_db.services.hub import upload_job_files
    from endoreg_db.services.hub.cleanup import additional_source_paths

    _root, _sensitive, transcoding = _configure_storage_layout(mock_storage, "intent")
    monkeypatch.setattr(
        create_from_file_module,
        "get_runtime_paths",
        lambda: mock_storage.model_copy(update={"transcoding": transcoding}),
    )
    monkeypatch.setattr(
        create_from_file_module, "ensure_video_file_profile", _copy_profile_candidate
    )
    source = tmp_path / "raw-intent.mp4"
    source.write_bytes(b"raw-import-database-failure")
    center_name = "raw-intent-center"
    processor_name = "raw-intent-processor"
    center = Center.objects.create(name=center_name)
    EndoscopyProcessor.objects.create(name=processor_name)
    job = UploadJob.objects.create(
        source_center=center,
        content_hash=get_file_hash(source),
        content_type="video/mp4",
    )
    monkeypatch.setattr(upload_job_files, "current_upload_job_id", lambda: job.pk)
    registered_paths: list[Path] = []
    register = upload_job_files.register_upload_job_file

    def register_before_write(
        upload_job_id: UUID,
        path: Path,
        *,
        role: UploadJobFile.Role | None = None,
        planned: bool = False,
    ) -> None:
        assert planned
        assert not path.exists()
        register(upload_job_id, path, role=role, planned=planned)
        registered_paths.append(path)

    monkeypatch.setattr(
        upload_job_files, "register_upload_job_file", register_before_write
    )

    save_video = VideoFile.save

    def fail_video_save(self: VideoFile, *args: object, **kwargs: object) -> None:
        if published_before_failure:
            save_video(self)
        raise RuntimeError("video database publication failed")

    monkeypatch.setattr(VideoFile, "save", fail_video_save)
    with pytest.raises(RuntimeError, match="database publication failed"):
        create_from_file_module._create_from_file(
            VideoFile,
            source,
            center_name,
            processor_name,
            job.content_hash,
        )

    assert len(registered_paths) == 1
    entry = UploadJobFile.objects.get(upload_job=job, path=str(registered_paths[0]))
    assert entry.role == UploadJobFile.Role.RETAINED
    assert registered_paths[0].is_file()
    assert registered_paths[0].read_bytes().startswith(b"LXENC01")
    assert (
        VideoFile.objects.filter(raw_video_hash=job.content_hash).exists()
        is published_before_failure
    )
    disposable, _blocker = additional_source_paths(job)
    assert registered_paths[0] not in disposable
    assert source.exists()
