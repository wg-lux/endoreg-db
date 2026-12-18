from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
from weakref import ReferenceType, ref

import pytest
from django.core.files.base import ContentFile
from django.db.models.deletion import Collector
from tests.helpers.default_objects import media_client
from django.utils import timezone

from endoreg_db.exceptions import MediaOperationDeferred
from endoreg_db.models import (
    AIDataSet,
    Center,
    Frame,
    ImageClassificationAnnotation,
    Label,
    MediaOperationLease,
    UploadJob,
    VideoFile,
)
from endoreg_db.models.hub.upload_job_file import UploadJobFile
from endoreg_db.models.media.video.hls_artifact import VideoHlsArtifact
from endoreg_db.schemas.processed_video_cleanup import ProcessedGenerationCleanupReceipt
from endoreg_db.services.hub.upload_job_files import (
    register_upload_job_file,
    track_upload_job_files,
)
from endoreg_db.services.video_files import deletion, io
from endoreg_db.services.video_files.io import get_temp_anonymized_video_frame_dir
from endoreg_db.utils.file_operations import atomic_write_file
from endoreg_db.utils.paths import get_runtime_paths
from endoreg_db.utils.storage.video_fields import VideoArtifactFieldFile

pytestmark = pytest.mark.django_db
SOURCE = b"original video source"


@pytest.fixture
def video() -> VideoFile:
    item = VideoFile.objects.create(
        center=Center.objects.create(name=f"delete-{uuid4().hex}"),
        raw_video_hash=sha256(SOURCE).hexdigest(),
    )
    assert isinstance(item.raw_file, VideoArtifactFieldFile)
    item.raw_file.save(f"{item.raw_video_hash}.mp4", ContentFile(SOURCE))
    return item


@pytest.fixture
def job(video: VideoFile) -> UploadJob:
    return UploadJob.objects.create(
        source_center=video.center,
        content_hash=video.raw_video_hash,
        content_type="video/mp4",
        file=ContentFile(SOURCE, name="original.mp4"),
        status=UploadJob.Status.ERROR,
        error_code=UploadJob.ErrorCode.PROCESSING_FAILED,
        source_file_persisted=True,
        retryable=False,
    )


def test_delete_removes_upload_and_original_drop(
    video: VideoFile, job: UploadJob
) -> None:
    original = get_runtime_paths().watcher_video_drop / "original.mp4"
    atomic_write_file(destination=original, content=[SOURCE])
    job.processing_provenance = {"watched_path": str(original)}
    job.save()
    upload = Path(job.file.path)
    video.delete()
    job.refresh_from_db()
    assert not upload.exists() and not original.exists()
    assert job.cleanup_status == UploadJob.CleanupStatus.COMPLETED
    assert not job.source_file_persisted and not job.file.name
    assert job.status == UploadJob.Status.ERROR


def test_full_deletion_removes_dataset_frames_before_commit(video: VideoFile) -> None:
    frame = Frame.objects.create(
        video=video, frame_number=0, relative_path="frame.jpg", is_extracted=True
    )
    frame_path = frame.file_path
    temporary = get_temp_anonymized_video_frame_dir(video) / "frame.jpg"
    for path in (frame_path, temporary):
        atomic_write_file(destination=path, content=[b"frame"])
    annotation = ImageClassificationAnnotation.objects.create(
        frame=frame,
        label=Label.objects.create(name="delete-frame"),
        value=True,
    )
    dataset = AIDataSet.objects.create(
        name="delete-frame-dataset",
        dataset_type=AIDataSet.DATASET_TYPE_IMAGE,
        ai_model_type=AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL,
    )
    dataset.image_annotations.add(annotation)
    video_id = video.pk
    response = media_client(video.center).delete(
        f"/api/media-management/force-remove/video/{video_id}/"
    )
    # pytest's outer transaction has not committed: cleanup must already be done.
    assert response.status_code == 200, response.content
    assert not frame_path.exists() and not temporary.exists()
    assert not VideoFile.objects.filter(pk=video_id).exists()
    assert not Frame.objects.filter(pk=frame.pk).exists()
    assert not dataset.image_annotations.exists()
    assert AIDataSet.objects.filter(pk=dataset.pk).exists()


def test_preflight_collector_released_before_storage_cleanup(
    video: VideoFile, monkeypatch: pytest.MonkeyPatch
) -> None:
    preflight: ReferenceType[Collector] | None = None
    delete_owned_files = io.delete_video_owned_files

    def capture_collector(*, using: str) -> Collector:
        nonlocal preflight
        collector = Collector(using=using)
        preflight = ref(collector)
        return collector

    def check_collector_released(item: VideoFile, *, missing_ok: bool) -> None:
        assert preflight is not None
        assert preflight() is None
        delete_owned_files(item, missing_ok=missing_ok)

    monkeypatch.setattr(io, "Collector", capture_collector)
    monkeypatch.setattr(io, "delete_video_owned_files", check_collector_released)
    video_id = video.pk
    video.delete()
    assert not VideoFile.objects.filter(pk=video_id).exists()


@pytest.mark.parametrize("fail_after_removal", [False, True])
def test_frame_cleanup_failure_keeps_owner_and_is_retryable(
    video: VideoFile,
    monkeypatch: pytest.MonkeyPatch,
    fail_after_removal: bool,
) -> None:
    directory = get_temp_anonymized_video_frame_dir(video)
    atomic_write_file(destination=directory / "frame.jpg", content=[b"frame"])
    original_remove = deletion.safe_rmtree

    def fail(path: Path, *, missing_ok: bool = True) -> None:
        if path == directory:
            if fail_after_removal:
                original_remove(path, missing_ok=missing_ok)
            raise OSError("frame directory cleanup failed")
        original_remove(path, missing_ok=missing_ok)

    monkeypatch.setattr(deletion, "safe_rmtree", fail)
    endpoint = f"/api/media-management/force-remove/video/{video.pk}/"
    response = media_client(video.center).delete(endpoint)
    assert response.status_code == 500
    assert VideoFile.objects.filter(pk=video.pk).exists()
    assert video.raw_file.storage.exists(str(video.raw_file.name))
    monkeypatch.setattr(deletion, "safe_rmtree", original_remove)
    response = media_client(video.center).delete(endpoint)
    assert response.status_code == 200, response.content
    assert not directory.exists()
    assert not VideoFile.objects.filter(pk=video.pk).exists()


def test_frame_directory_symlink_blocks_deletion(
    video: VideoFile, tmp_path: Path
) -> None:
    original = tmp_path / "unrelated.jpg"
    atomic_write_file(destination=original, content=[b"unrelated"])
    directory = get_temp_anonymized_video_frame_dir(video)
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.symlink_to(tmp_path, target_is_directory=True)
    try:
        with pytest.raises(ValueError, match="symbolic-link"):
            video.delete()
        assert original.read_bytes() == b"unrelated"
        assert video.raw_file.storage.exists(str(video.raw_file.name))
        assert VideoFile.objects.filter(pk=video.pk).exists()
    finally:
        directory.unlink()


@pytest.mark.parametrize("field_name", ["raw_file", "processed_file"])
def test_force_removal_preserves_record_on_storage_failure(
    video: VideoFile, monkeypatch: pytest.MonkeyPatch, field_name: str
) -> None:
    video.processed_file.save("processed.mp4", ContentFile(b"processed"))
    field = getattr(video, field_name)
    name = field.name
    storage = field.storage
    original_delete = storage.delete

    def fail_selected_delete(storage_name: str) -> None:
        if storage_name == name:
            raise PermissionError("storage deletion denied")
        original_delete(storage_name)

    monkeypatch.setattr(storage, "delete", fail_selected_delete)
    response = media_client(video.center).delete(
        f"/api/media-management/force-remove/video/{video.pk}/"
    )
    assert response.status_code == 500
    assert VideoFile.objects.filter(pk=video.pk).exists()
    assert storage.exists(name)
    monkeypatch.setattr(storage, "delete", original_delete)
    response = media_client(video.center).delete(
        f"/api/media-management/force-remove/video/{video.pk}/"
    )
    assert response.status_code == 200, response.content
    assert not storage.exists(name)


@pytest.mark.parametrize(
    "blocker", ["retry", "processing", "lease", "changed", "outside", "symlink"]
)
def test_source_blockers_preserve_all_files(
    video: VideoFile,
    job: UploadJob,
    blocker: str,
    tmp_path: Path,
) -> None:
    upload = Path(job.file.path)
    if blocker == "retry":
        job.status = UploadJob.Status.RETRYING
        job.retryable = True
        job.next_retry_at = timezone.now() + timedelta(minutes=5)
        job.retry_count = 1
    elif blocker == "processing":
        job.status = UploadJob.Status.PROCESSING
        job.error_code = UploadJob.ErrorCode.NONE
    elif blocker == "lease":
        job.processing_lease_owner = "test-import-worker"
        job.processing_heartbeat_at = timezone.now()
        job.processing_lease_expires_at = timezone.now() + timedelta(minutes=5)
    elif blocker == "changed":
        atomic_write_file(destination=upload, content=[b"different source"])
    elif blocker == "outside":
        job.processing_provenance = {"watched_path": str(tmp_path / "original.mp4")}
    else:
        link = get_runtime_paths().watcher_video_drop / f"{uuid4().hex}.mp4"
        link.symlink_to(upload)
        job.processing_provenance = {"watched_path": str(link)}
    job.save()
    with pytest.raises(ValueError):
        video.delete()
    assert upload.exists()
    assert video.raw_file.storage.exists(str(video.raw_file.name))
    assert VideoFile.objects.filter(pk=video.pk).exists()


@pytest.mark.parametrize("legacy_output_present", [True, False])
def test_legacy_processed_working_file_blocks_deletion(
    video: VideoFile, job: UploadJob, legacy_output_present: bool
) -> None:
    field = video.processed_file
    assert isinstance(field, VideoArtifactFieldFile)
    legacy_name = f"{video.raw_video_hash}.{uuid4().hex}.mp4"
    if legacy_output_present:
        field.save(legacy_name, ContentFile(b"unverified prior generation"))
    field.save(f"{video.raw_video_hash}.{uuid4().hex}.mp4", ContentFile(b"current"))
    legacy_path = Path(field.path).with_name(legacy_name)
    register_upload_job_file(
        job.pk, legacy_path, role=UploadJobFile.Role.WORKING, planned=True
    )
    frame_path = get_temp_anonymized_video_frame_dir(video) / "frame.jpg"
    atomic_write_file(destination=frame_path, content=[b"frame"])
    upload_path = Path(job.file.path)

    with pytest.raises(ValueError, match="source_path_unsafe"):
        video.delete()

    assert legacy_path.exists() is legacy_output_present
    assert frame_path.exists() and upload_path.exists()
    assert video.raw_file.storage.exists(str(video.raw_file.name))
    assert field.storage.exists(str(field.name))
    assert VideoFile.objects.filter(pk=video.pk).exists()
    assert UploadJobFile.objects.filter(
        upload_job=job, path=str(legacy_path), removed_at__isnull=True
    ).exists()


def _publish_tracked_processed_file(video: VideoFile, job: UploadJob) -> Path:
    field = video.processed_file
    assert isinstance(field, VideoArtifactFieldFile)
    with track_upload_job_files(job):
        field.save(
            f"{video.raw_video_hash}.{uuid4().hex}.mp4", ContentFile(b"processed")
        )
    entry = UploadJobFile.objects.get(
        upload_job=job,
        path__startswith=f"{Path(field.path).parent}/",
        path__endswith=".tmp",
        role=UploadJobFile.Role.WORKING,
    )
    temporary = Path(entry.path)
    assert entry.removed_at is not None
    assert not temporary.exists()
    return temporary


def test_absent_encrypted_publication_temporary_allows_guarded_deletion(
    video: VideoFile, job: UploadJob
) -> None:
    _publish_tracked_processed_file(video, job)
    video_id = video.pk
    field = video.processed_file
    processed_name = str(field.name)
    upload_path = Path(job.file.path)

    video.delete()

    assert not VideoFile.objects.filter(pk=video_id).exists()
    assert not field.storage.exists(processed_name)
    assert not upload_path.exists()


@pytest.mark.parametrize("as_symlink", [False, True])
def test_recreated_encrypted_publication_temporary_blocks_deletion(
    video: VideoFile, job: UploadJob, as_symlink: bool
) -> None:
    temporary = _publish_tracked_processed_file(video, job)
    field = video.processed_file
    if as_symlink:
        temporary.symlink_to(temporary.with_suffix(".missing"))
    else:
        name = temporary.relative_to(get_runtime_paths().storage).as_posix()
        assert field.storage.save(name, ContentFile(b"recreated artifact")) == name

    with pytest.raises(ValueError, match="source_path_unsafe"):
        video.delete()

    if as_symlink:
        assert temporary.is_symlink()
    else:
        assert temporary.is_file()
    assert field.storage.exists(str(field.name))
    assert VideoFile.objects.filter(pk=video.pk).exists()


def test_playback_blocks_deletion(video: VideoFile, job: UploadJob) -> None:
    MediaOperationLease.objects.create(
        video=video,
        lease_type="stream",
        token=uuid4(),
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    with pytest.raises(MediaOperationDeferred):
        video.delete()
    assert Path(job.file.path).exists()


def test_shared_upload_blocks_deletion(video: VideoFile, job: UploadJob) -> None:
    other = VideoFile.objects.create(
        center=video.center,
        raw_video_hash=sha256(b"other").hexdigest(),
        processed_file=job.file.name,
    )
    with pytest.raises(ValueError, match="shared"):
        video.delete()
    assert Path(job.file.path).exists()
    assert VideoFile.objects.filter(pk=other.pk).exists()


def test_same_filename_different_content_is_preserved(
    video: VideoFile, job: UploadJob
) -> None:
    other = UploadJob.objects.create(
        source_center=video.center,
        content_hash=sha256(b"other").hexdigest(),
        content_type="video/mp4",
        file=ContentFile(b"other", name="original.mp4"),
    )
    other_path = Path(other.file.path)
    video.delete()
    assert other_path.read_bytes() == b"other"


def test_failure_keeps_database_ownership_and_retry_works(
    video: VideoFile,
    job: UploadJob,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_unlink = deletion.safe_unlink_file

    def fail(path: Path, *, missing_ok: bool = True) -> None:
        original_unlink(path, missing_ok=missing_ok)
        raise OSError("interrupted after unlink")

    monkeypatch.setattr(deletion, "safe_unlink_file", fail)
    with pytest.raises(OSError):
        video.delete()
    job.refresh_from_db()
    assert job.file.name and job.source_file_persisted
    assert VideoFile.objects.filter(pk=video.pk).exists()
    monkeypatch.setattr(deletion, "safe_unlink_file", original_unlink)
    video.delete()
    job.refresh_from_db()
    assert not job.source_file_persisted


def test_receipts_remove_old_and_intermediate_generations_and_failed_hls(
    video: VideoFile,
) -> None:
    field = video.processed_file
    assert isinstance(field, VideoArtifactFieldFile)
    names: list[str] = []
    for payload in (b"old", b"intermediate", b"current"):
        field.save(f"{video.raw_video_hash}.{uuid4().hex}.mp4", ContentFile(payload))
        names.append(str(field.name))
    receipt = ProcessedGenerationCleanupReceipt(
        source_name=names[0],
        source_sha256=sha256(b"old").hexdigest(),
        replacement_name=names[1],
        replacement_sha256=sha256(b"intermediate").hexdigest(),
        committed=True,
    )
    video.meta = {"processed_generation_cleanup": [receipt.model_dump(mode="json")]}
    video.save()
    artifact = VideoHlsArtifact.objects.create(
        video=video,
        artifact_kind="processed",
        status="failed",
        error_code=VideoHlsArtifact.ErrorCode.MATERIALIZATION_FAILED,
    )
    segment = (
        get_runtime_paths().streamable_videos_processed_media
        / "hls"
        / str(video.uuid)
        / str(artifact.key_id)
        / "v0"
        / "segment.ts"
    )
    atomic_write_file(destination=segment, content=[b"segment"])
    video.delete()
    assert all(not field.storage.exists(name) for name in names)
    assert not segment.exists()
    assert not VideoHlsArtifact.objects.filter(pk=artifact.pk).exists()
