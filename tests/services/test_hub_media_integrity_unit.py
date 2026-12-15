from __future__ import annotations

import pytest
from django.core.files.base import ContentFile

from endoreg_db.models import Center, RawPdfFile, SensitiveMeta, VideoFile, VideoMeta
from endoreg_db.models.hub.upload_job import UploadJob
from endoreg_db.services.hub.media_integrity import (
    MediaIntegrityResult,
    MediaIntegrityStatus,
    check_report_media_integrity,
    check_upload_job_import_completion,
    check_upload_job_media_integrity,
    check_video_media_integrity,
    video_integrity_failure_allows_existing_video_reprocessing,
)
from endoreg_db.services.media.state import update_media_state
from endoreg_db.utils.hashs import get_bytes_hash
from tests.helpers.pdf import render_single_page_pdf


@pytest.fixture
def center(db: object) -> Center:
    return Center.objects.create(name="Integrity Center")


@pytest.fixture
def processed_video(center: Center) -> VideoFile:
    # Integrity checks storage readability. Media decoding has its own tests.
    source = b"raw video payload"
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=get_bytes_hash(source),
        raw_file=ContentFile(source, name="raw.mp4"),
        processed_file=ContentFile(b"processed video payload", name="processed.mp4"),
        video_meta=VideoMeta.objects.create(center=center),
        sensitive_meta=SensitiveMeta.objects.create(center=center),
    )
    update_media_state(
        video.get_or_create_state(),
        changes={"processing_started": True, "anonymized": True},
    )
    return video


@pytest.mark.no_db
@pytest.mark.parametrize(
    ("status", "artifacts", "recoverable"),
    [
        (MediaIntegrityStatus.STATE_NOT_VALIDATED, (), True),
        (MediaIntegrityStatus.HASH_MISMATCH, ("raw_video_hash",), False),
        (MediaIntegrityStatus.ARTIFACT_MISSING, ("processed_file",), True),
        (MediaIntegrityStatus.ARTIFACT_MISSING, ("raw_file",), False),
    ],
)
def test_in_place_reprocessing_requires_recoverable_state_and_usable_raw_source(
    status: MediaIntegrityStatus, artifacts: tuple[str, ...], recoverable: bool
) -> None:
    result = MediaIntegrityResult(
        ok=False,
        status=status,
        reason=status.value,
        content_hash="a" * 64,
        missing_artifacts=artifacts,
    )

    allowed = video_integrity_failure_allows_existing_video_reprocessing(result)

    assert allowed is recoverable


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("contents", "status"),
    [
        (None, MediaIntegrityStatus.ARTIFACT_MISSING),
        (b"", MediaIntegrityStatus.ARTIFACT_UNREADABLE),
    ],
)
def test_recording_integrity_requires_readable_raw_artifact(
    processed_video: VideoFile, contents: bytes | None, status: MediaIntegrityStatus
) -> None:
    if contents is None:
        processed_video.raw_file.storage.delete(str(processed_video.raw_file.name))
    else:
        processed_video.raw_file.save("empty.mp4", ContentFile(contents))

    result = check_video_media_integrity(
        processed_video, content_hash=processed_video.raw_video_hash
    )

    assert result.ok is False
    assert result.status == status
    assert result.missing_artifacts == ("raw_file",)


@pytest.mark.django_db
@pytest.mark.parametrize("require_review", [True, False], ids=["review", "replay"])
def test_processed_recording_review_gate(
    processed_video: VideoFile, require_review: bool
) -> None:
    state = processed_video.get_or_create_state()
    job = UploadJob.objects.create(
        source_center=processed_video.center,
        content_hash=processed_video.raw_video_hash,
        content_type="video/mp4",
    )
    check = (
        check_upload_job_media_integrity
        if require_review
        else check_upload_job_import_completion
    )

    result = check(job)

    assert result.ok is (not require_review)
    assert result.status == (
        MediaIntegrityStatus.STATE_NOT_VALIDATED
        if require_review
        else MediaIntegrityStatus.OK
    )
    assert result.media_pk == processed_video.pk
    state.refresh_from_db()
    assert state.anonymization_validated is False


@pytest.mark.django_db
@pytest.mark.parametrize(
    "missing_field", ["video_meta", "sensitive_meta"], ids=["technical", "sensitive"]
)
def test_processing_replay_requires_both_metadata_records(
    processed_video: VideoFile, missing_field: str
) -> None:
    setattr(processed_video, missing_field, None)

    result = check_video_media_integrity(
        processed_video,
        content_hash=processed_video.raw_video_hash,
        require_review=False,
    )

    assert result.ok is False
    assert result.status == MediaIntegrityStatus.METADATA_MISSING
    assert result.missing_artifacts == (missing_field,)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("source_system", "tier", "ingest_variant", "has_raw", "status"),
    [
        (
            "watcher",
            UploadJob.StorageTier.UPLOAD_WATCHER,
            "",
            True,
            MediaIntegrityStatus.OK,
        ),
        (
            "watcher",
            UploadJob.StorageTier.UPLOAD_WATCHER,
            "",
            False,
            MediaIntegrityStatus.ARTIFACT_MISSING,
        ),
        (
            "watcher",
            UploadJob.StorageTier.UPLOAD_PREANONYMIZED,
            "",
            False,
            MediaIntegrityStatus.OK,
        ),
        (
            "watcher",
            UploadJob.StorageTier.UPLOAD_WATCHER,
            "preanonymized",
            False,
            MediaIntegrityStatus.OK,
        ),
        (
            "watcher_preanonymized",
            UploadJob.StorageTier.UPLOAD_WATCHER,
            "",
            False,
            MediaIntegrityStatus.OK,
        ),
    ],
    ids=["raw", "missing-raw", "storage-tier", "provenance", "source-system"],
)
def test_recording_upload_checks_artifacts_for_ingest_variant(
    processed_video: VideoFile,
    source_system: str,
    tier: UploadJob.StorageTier,
    ingest_variant: str,
    has_raw: bool,
    status: MediaIntegrityStatus,
) -> None:
    if not has_raw:
        processed_video.raw_file.delete()
    update_media_state(
        processed_video.get_or_create_state(), changes={"anonymization_validated": True}
    )
    job = UploadJob.objects.create(
        source_center=processed_video.center,
        content_hash=processed_video.raw_video_hash,
        content_type="video/mp4",
        source_system=source_system,
        storage_tier=tier,
        processing_provenance={"ingest_variant": ingest_variant}
        if ingest_variant
        else {},
    )

    result = check_upload_job_media_integrity(job)

    assert result.status == status
    assert result.ok is (status == MediaIntegrityStatus.OK)
    assert result.media_pk == processed_video.pk


@pytest.mark.no_db
def test_report_integrity_requires_content_hash() -> None:
    content_hash = "   "

    result = check_report_media_integrity(None, content_hash=content_hash)

    assert result.ok is False
    assert result.status == MediaIntegrityStatus.MISSING_CONTENT_HASH
    assert result.content_hash == ""


@pytest.mark.no_db
def test_upload_integrity_rejects_unsupported_content_type() -> None:
    job = UploadJob(content_hash="a" * 64, content_type="image/tiff")

    result = check_upload_job_media_integrity(job)

    assert result.ok is False
    assert result.status == MediaIntegrityStatus.UNSUPPORTED_CONTENT_TYPE


@pytest.mark.django_db
@pytest.mark.parametrize("changed", [False, True], ids=["original", "changed"])
def test_report_upload_checks_processed_bytes_against_approved_digest(
    center: Center, changed: bool
) -> None:
    approved_pdf = render_single_page_pdf("Approved report")
    stored_pdf = render_single_page_pdf("Changed report") if changed else approved_pdf
    report = RawPdfFile.objects.create(
        center=center,
        pdf_hash=get_bytes_hash(render_single_page_pdf("Original report")),
        processed_file=ContentFile(stored_pdf, name="processed.pdf"),
    )
    state = report.get_or_create_state()
    update_media_state(
        state,
        changes={
            "processing_started": True,
            "anonymized": True,
            "anonymization_validated": True,
            "processed_file_sha256": get_bytes_hash(approved_pdf),
        },
    )
    job = UploadJob.objects.create(
        source_center=center,
        content_hash=report.pdf_hash,
        content_type="application/pdf",
    )

    result = check_upload_job_media_integrity(job)

    assert result.ok is (not changed)
    assert result.status == (
        MediaIntegrityStatus.STATE_NOT_PROCESSED if changed else MediaIntegrityStatus.OK
    )
    assert result.media_pk == report.pk
    if changed:
        assert "does not match its persisted SHA-256" in result.reason


@pytest.mark.django_db
@pytest.mark.parametrize(
    "content_type", ["video/mp4", "application/pdf"], ids=["recording", "report"]
)
def test_upload_integrity_never_uses_another_centers_media(
    center: Center, content_type: str
) -> None:
    foreign = Center.objects.create(name="Integrity Foreign")
    content_hash = "b" * 64
    if content_type == "video/mp4":
        VideoFile.objects.create(center=foreign, raw_video_hash=content_hash)
    else:
        RawPdfFile.objects.create(center=foreign, pdf_hash=content_hash)
    job = UploadJob.objects.create(
        source_center=center, content_type=content_type, content_hash=content_hash
    )

    result = check_upload_job_media_integrity(job)

    assert result.ok is False
    assert result.status == MediaIntegrityStatus.MEDIA_RECORD_MISSING
    assert result.media_pk is None
