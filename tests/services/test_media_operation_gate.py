from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Protocol, cast

import pytest
from django.db import transaction
from django.utils import timezone

from endoreg_db.models import Center, VideoFile
from endoreg_db.models.media.operation_lease import MediaOperationLease
from endoreg_db.models.media.video.video_processing import VideoProcessingHistory
import endoreg_db.services.video_files.segment_blackening as blackening
from endoreg_db.services.media.operation_gate import (
    FFMPEG_STREAM_THROTTLE_NORMAL,
    FFMPEG_STREAM_THROTTLE_STREAMING,
    MediaOperationDeferred,
    MediaOperationLeaseAcquisition,
    MediaOperationLeaseType,
    acquire_media_operation_lease,
    acquire_video_transcode_lease,
    assert_video_transcode_lease,
    active_media_operation_lease_summary,
    create_segment_update_lease_on_commit,
    create_video_segment_update_lease,
    create_video_stream_lease,
    defer_if_video_media_busy,
    get_ffmpeg_stream_throttle_state,
    release_video_transcode_lease,
    renew_video_transcode_lease,
    renew_video_artifact_write_lease,
    TranscodeLeaseClaim,
    video_artifact_mutation,
    video_segment_mutation,
    video_transcode_lease,
    video_transcode_publication,
    video_has_active_media_operation_leases,
    wrap_iterator_with_media_lease,
)


def _create_video() -> VideoFile:
    center = Center.objects.create(
        name=f"media-operation-gate-{uuid.uuid4().hex[:8]}",
        display_name="Media Operation Gate",
    )
    return VideoFile.objects.create(
        center=center,
        raw_video_hash=f"media-operation-gate-{uuid.uuid4().hex}",
    )


class _LeaseWithExpiresAt(Protocol):
    expires_at: datetime


class _LeaseWithLeaseType(Protocol):
    lease_type: str


class _HistoryStatusDetails(Protocol):
    status: str
    details: str


def _json_datetime(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


@pytest.mark.django_db
def test_active_lease_summary_expires_stale_rows_for_video_only() -> None:
    video = _create_video()
    other_video = _create_video()
    stale_lease = MediaOperationLease.objects.create(
        video=video,
        lease_type=MediaOperationLease.LEASE_STREAM,
        expires_at=timezone.now() - timedelta(seconds=1),
    )
    active_lease = create_video_segment_update_lease(video, ttl_seconds=30)
    other_lease = MediaOperationLease.objects.create(
        video=other_video,
        lease_type=MediaOperationLease.LEASE_STREAM,
        expires_at=timezone.now() - timedelta(seconds=1),
    )

    summary = active_media_operation_lease_summary(video.pk)
    active_lease_expires_at = cast(_LeaseWithExpiresAt, active_lease).expires_at

    assert summary == [
        {
            "lease_type": MediaOperationLease.LEASE_SEGMENT_UPDATE,
            "expires_at": active_lease_expires_at,
        }
    ]
    assert not MediaOperationLease.objects.filter(pk=stale_lease.pk).exists()
    assert MediaOperationLease.objects.filter(pk=other_lease.pk).exists()
    assert video_has_active_media_operation_leases(video.pk) is True


@pytest.mark.django_db
def test_stream_iterator_releases_lease_after_consumption() -> None:
    video = _create_video()
    lease = create_video_stream_lease(video, file_type="processed", ttl_seconds=30)
    assert lease is not None

    body = b"".join(wrap_iterator_with_media_lease([b"abc", b"def"], lease))

    assert body == b"abcdef"
    assert not MediaOperationLease.objects.filter(pk=lease.pk).exists()


@pytest.mark.django_db
def test_public_lease_acquisition_uses_typed_request_and_renews_exact_match() -> None:
    video = _create_video()
    first_expiry = timezone.now() + timedelta(seconds=30)
    request = MediaOperationLeaseAcquisition(
        video_id=video.pk,
        lease_type=MediaOperationLeaseType.STREAM,
        expires_at=first_expiry,
        metadata={"file_type": "processed"},
        renew_matching=True,
    )

    first = acquire_media_operation_lease(request=request)
    later_expiry = first_expiry + timedelta(seconds=30)
    replay = acquire_media_operation_lease(
        request=MediaOperationLeaseAcquisition(
            video_id=video.pk,
            lease_type=MediaOperationLeaseType.STREAM,
            expires_at=later_expiry,
            metadata={"file_type": "processed"},
            renew_matching=True,
        )
    )

    assert replay.pk == first.pk
    assert replay.expires_at == later_expiry


@pytest.mark.django_db
def test_ffmpeg_stream_throttle_state_is_normal_without_leases() -> None:
    state = get_ffmpeg_stream_throttle_state()

    assert state["mode"] == FFMPEG_STREAM_THROTTLE_NORMAL
    assert state["active_stream_leases"] == 0
    assert state["expired_leases"] == 0
    assert "next_stream_lease_expiry" not in state


@pytest.mark.django_db
def test_ffmpeg_stream_throttle_state_is_streaming_for_active_stream_lease() -> None:
    video = _create_video()
    lease = create_video_stream_lease(video, file_type="processed", ttl_seconds=30)
    assert lease is not None

    state = get_ffmpeg_stream_throttle_state()

    assert state["mode"] == FFMPEG_STREAM_THROTTLE_STREAMING
    assert state["active_stream_leases"] == 1
    assert state["expired_leases"] == 0
    assert "next_stream_lease_expiry" in state
    assert state["next_stream_lease_expiry"] == _json_datetime(
        cast(_LeaseWithExpiresAt, lease).expires_at
    )


@pytest.mark.django_db
def test_ffmpeg_stream_throttle_state_expires_stale_stream_leases() -> None:
    video = _create_video()
    stale_lease = MediaOperationLease.objects.create(
        video=video,
        lease_type=MediaOperationLease.LEASE_STREAM,
        expires_at=timezone.now() - timedelta(seconds=1),
    )

    state = get_ffmpeg_stream_throttle_state()

    assert state["mode"] == FFMPEG_STREAM_THROTTLE_NORMAL
    assert state["active_stream_leases"] == 0
    assert state["expired_leases"] == 1
    assert not MediaOperationLease.objects.filter(pk=stale_lease.pk).exists()


@pytest.mark.django_db
def test_ffmpeg_stream_throttle_state_ignores_segment_update_leases() -> None:
    video = _create_video()
    create_video_segment_update_lease(video, ttl_seconds=30)

    state = get_ffmpeg_stream_throttle_state()

    assert state["mode"] == FFMPEG_STREAM_THROTTLE_NORMAL
    assert state["active_stream_leases"] == 0


@pytest.mark.django_db
def test_defer_if_video_media_busy_marks_history_without_running_rebuild() -> None:
    video = _create_video()
    create_video_stream_lease(video, file_type="processed", ttl_seconds=30)
    history = VideoProcessingHistory.objects.create(
        video=video,
        operation=VideoProcessingHistory.OPERATION_REPROCESSING,
        status=VideoProcessingHistory.STATUS_PENDING,
        config=blackening.blackening_history_config(only_validated=False),
    )

    with pytest.raises(MediaOperationDeferred, match="media operation leases"):
        defer_if_video_media_busy(video_id=video.pk, history=history)

    history.refresh_from_db()
    history_state = cast(_HistoryStatusDetails, history)
    assert history_state.status == VideoProcessingHistory.STATUS_PENDING
    assert "media operation leases are active" in history_state.details


@pytest.mark.django_db(transaction=True)
def test_segment_update_lease_is_created_after_transaction_commit() -> None:
    video = _create_video()

    with transaction.atomic():
        create_segment_update_lease_on_commit(video)
        assert MediaOperationLease.objects.filter(video=video).count() == 0

    lease = MediaOperationLease.objects.get(video=video)
    assert (
        cast(_LeaseWithLeaseType, lease).lease_type
        == MediaOperationLease.LEASE_SEGMENT_UPDATE
    )
    assert lease.metadata == {"source": "segment_validation"}


@pytest.mark.django_db
def test_transcode_claim_excludes_playback_segment_writes_and_duplicate_delivery() -> (
    None
):
    video = _create_video()
    claim = acquire_video_transcode_lease(video_id=video.pk)
    with pytest.raises(MediaOperationDeferred):
        acquire_video_transcode_lease(video_id=video.pk)
    with pytest.raises(MediaOperationDeferred):
        create_video_stream_lease(video, file_type="processed")
    with pytest.raises(MediaOperationDeferred):
        with video_segment_mutation(video_id=video.pk):
            pytest.fail("Segment mutation was admitted during exclusive transcode")
    release_video_transcode_lease(claim)
    with video_segment_mutation(video_id=video.pk):
        video.fps = 25
        video.save(update_fields=["fps"])


@pytest.mark.django_db
@pytest.mark.parametrize("operation", ["stream", "segment_update"])
def test_transcode_waits_for_preexisting_read_or_write_lease(operation: str) -> None:
    video = _create_video()
    if operation == "stream":
        create_video_stream_lease(video, file_type="processed")
    else:
        with video_segment_mutation(video_id=video.pk):
            pass
    with pytest.raises(MediaOperationDeferred):
        acquire_video_transcode_lease(video_id=video.pk)


@pytest.mark.django_db
def test_expired_worker_cannot_renew_publish_or_release_replacement_claim() -> None:
    video = _create_video()
    old = acquire_video_transcode_lease(video_id=video.pk)
    MediaOperationLease.objects.filter(token=old.token).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    current = acquire_video_transcode_lease(video_id=video.pk)
    with pytest.raises(MediaOperationDeferred):
        renew_video_transcode_lease(old)
    with pytest.raises(MediaOperationDeferred):
        with video_transcode_publication(old):
            pytest.fail("Expired worker entered publication")
    release_video_transcode_lease(old)
    assert_video_transcode_lease(current)


@pytest.mark.django_db
def test_publication_rolls_back_if_ownership_expires_before_commit() -> None:
    video = _create_video()
    initial_fps = video.fps
    claim = acquire_video_transcode_lease(video_id=video.pk)
    with pytest.raises(MediaOperationDeferred):
        with video_transcode_publication(claim) as locked_video:
            locked_video.fps = 17
            locked_video.save(update_fields=["fps"])
            MediaOperationLease.objects.filter(token=claim.token).update(
                expires_at=timezone.now() - timedelta(seconds=1)
            )
    video.refresh_from_db()
    assert video.fps == initial_fps


@pytest.mark.django_db
def test_claim_scope_allows_nested_rebuild_checks_but_never_playback_admission() -> (
    None
):
    video = _create_video()
    claim = acquire_video_transcode_lease(video_id=video.pk)
    with pytest.raises(MediaOperationDeferred):
        defer_if_video_media_busy(video_id=video.pk)
    with video_transcode_lease(video_id=video.pk, claim=claim):
        defer_if_video_media_busy(video_id=video.pk)
        assert not video_has_active_media_operation_leases(video.pk)
        with pytest.raises(MediaOperationDeferred):
            create_video_stream_lease(video, file_type="processed")
    assert_video_transcode_lease(claim)
    with pytest.raises(MediaOperationDeferred):
        defer_if_video_media_busy(video_id=video.pk)


@pytest.mark.django_db
def test_failed_heartbeat_fences_still_unexpired_claim() -> None:
    video = _create_video()
    claim = acquire_video_transcode_lease(video_id=video.pk)
    claim.heartbeat_failed.set()
    with pytest.raises(MediaOperationDeferred):
        with video_transcode_publication(claim):
            pytest.fail("Worker published after heartbeat failure")


@pytest.mark.django_db
def test_segment_admission_and_mutation_rollback_together() -> None:
    video = _create_video()
    with pytest.raises(RuntimeError, match="abort mutation"):
        with video_segment_mutation(video_id=video.pk):
            assert MediaOperationLease.objects.filter(video=video).exists()
            raise RuntimeError("abort mutation")
    assert not MediaOperationLease.objects.filter(video=video).exists()
    acquire_video_transcode_lease(video_id=video.pk)


@pytest.mark.django_db
def test_unowned_model_timeline_mutation_is_rejected_during_transcode() -> None:
    video = _create_video()
    old_fps = video.fps
    claim = acquire_video_transcode_lease(video_id=video.pk)
    video.fps = 25
    with pytest.raises(MediaOperationDeferred):
        video.save(update_fields=["fps"])
    video.refresh_from_db()
    assert video.fps == old_fps
    with video_transcode_publication(claim) as current:
        current.fps = 25
        current.save(update_fields=["fps"])
    video.refresh_from_db()
    assert video.fps == 25


@pytest.mark.django_db
def test_expired_artifact_writer_is_retained_as_fail_closed_barrier() -> None:
    video = _create_video()
    writer = MediaOperationLease.objects.create(
        video=video,
        lease_type=MediaOperationLease.LEASE_ARTIFACT_WRITE,
        expires_at=timezone.now() - timedelta(seconds=1),
    )
    assert video_has_active_media_operation_leases(video.pk)
    assert MediaOperationLease.objects.filter(pk=writer.pk).exists()
    with pytest.raises(MediaOperationDeferred):
        acquire_video_transcode_lease(video_id=video.pk)
    with pytest.raises(MediaOperationDeferred):
        create_video_stream_lease(video, file_type="processed")
    with pytest.raises(MediaOperationDeferred):
        with video_artifact_mutation(video_id=video.pk):
            pytest.fail("Expired writer was replaced while IO may still run")


@pytest.mark.django_db
def test_nested_artifact_writer_retains_single_barrier_through_exception() -> None:
    video = _create_video()
    with pytest.raises(RuntimeError, match="storage failed"):
        with video_artifact_mutation(video_id=video.pk):
            with video_artifact_mutation(video_id=video.pk):
                assert MediaOperationLease.objects.filter(video=video).count() == 1
                with pytest.raises(MediaOperationDeferred):
                    acquire_video_transcode_lease(video_id=video.pk)
                raise RuntimeError("storage failed")
    assert not MediaOperationLease.objects.filter(video=video).exists()


@pytest.mark.django_db
def test_transcode_expiry_during_storage_io_keeps_writer_barrier_until_return() -> None:
    video = _create_video()
    claim = acquire_video_transcode_lease(video_id=video.pk)
    with pytest.raises(MediaOperationDeferred):
        with video_transcode_lease(video_id=video.pk, claim=claim):
            with video_artifact_mutation(video_id=video.pk):
                MediaOperationLease.objects.filter(token=claim.token).update(
                    expires_at=timezone.now() - timedelta(seconds=1)
                )
                with pytest.raises(MediaOperationDeferred):
                    acquire_video_transcode_lease(video_id=video.pk)
    assert not MediaOperationLease.objects.filter(
        video=video,
        lease_type=MediaOperationLease.LEASE_ARTIFACT_WRITE,
    ).exists()


@pytest.mark.django_db(transaction=True)
def test_artifact_writer_allows_owned_hls_checks_but_blocks_other_admission() -> None:
    video = _create_video()
    with video_artifact_mutation(video_id=video.pk):
        assert not video_has_active_media_operation_leases(video.pk)
        defer_if_video_media_busy(video_id=video.pk)
        with pytest.raises(MediaOperationDeferred):
            create_video_stream_lease(video, file_type="processed")
        with pytest.raises(MediaOperationDeferred):
            acquire_video_transcode_lease(video_id=video.pk)
        MediaOperationLease.objects.filter(video=video).update(
            expires_at=timezone.now() - timedelta(seconds=1)
        )
        with pytest.raises(MediaOperationDeferred):
            video_has_active_media_operation_leases(video.pk)
        # Restore ownership so context exit tests the verified release path.
        MediaOperationLease.objects.filter(video=video).update(
            expires_at=timezone.now() + timedelta(seconds=30)
        )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "lease_type",
    [MediaOperationLeaseType.TRANSCODE, MediaOperationLeaseType.ARTIFACT_WRITE],
)
def test_exclusive_renewal_does_not_reacquire_the_cleanup_video_lock(
    lease_type: MediaOperationLeaseType, monkeypatch: pytest.MonkeyPatch
) -> None:
    video = _create_video()
    lease = acquire_media_operation_lease(
        request=MediaOperationLeaseAcquisition(
            video_id=video.pk,
            lease_type=lease_type,
            expires_at=timezone.now() + timedelta(seconds=10),
            metadata={},
        )
    )
    previous_expiry = lease.expires_at

    def reject_video_lock(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Heartbeat tried to lock the video being cleaned")

    # The real lease row is renewed. Any attempt to take the video lock fails,
    # reproducing the dependency that previously blocked/failed long cleanup.
    monkeypatch.setattr(VideoFile.objects, "select_for_update", reject_video_lock)
    if lease_type == MediaOperationLeaseType.TRANSCODE:
        renew_video_transcode_lease(
            TranscodeLeaseClaim(video_id=video.pk, token=lease.token)
        )
    else:
        renew_video_artifact_write_lease(video_id=video.pk, token=lease.token)
    lease.refresh_from_db()
    assert lease.expires_at > previous_expiry


@pytest.mark.django_db
@pytest.mark.parametrize(
    "lease_type",
    [MediaOperationLeaseType.TRANSCODE, MediaOperationLeaseType.ARTIFACT_WRITE],
)
def test_exclusive_renewal_never_revives_an_expired_token(
    lease_type: MediaOperationLeaseType,
) -> None:
    video = _create_video()
    expired_at = timezone.now() - timedelta(seconds=1)
    lease = MediaOperationLease.objects.create(
        video=video, lease_type=lease_type.value, expires_at=expired_at
    )
    with pytest.raises(MediaOperationDeferred):
        if lease_type == MediaOperationLeaseType.TRANSCODE:
            renew_video_transcode_lease(
                TranscodeLeaseClaim(video_id=video.pk, token=lease.token)
            )
        else:
            renew_video_artifact_write_lease(video_id=video.pk, token=lease.token)
    lease.refresh_from_db()
    assert lease.expires_at == expired_at


@pytest.mark.django_db
def test_writer_renewal_cannot_renew_a_different_lease_type_or_video() -> None:
    video = _create_video()
    other = _create_video()
    claim = acquire_video_transcode_lease(video_id=video.pk)
    with pytest.raises(MediaOperationDeferred):
        renew_video_artifact_write_lease(video_id=video.pk, token=claim.token)
    with pytest.raises(MediaOperationDeferred):
        renew_video_transcode_lease(
            TranscodeLeaseClaim(video_id=other.pk, token=claim.token)
        )
    assert_video_transcode_lease(claim)


@pytest.mark.django_db
def test_failed_transcode_heartbeat_cannot_extend_its_lease() -> None:
    video = _create_video()
    claim = acquire_video_transcode_lease(video_id=video.pk)
    lease = MediaOperationLease.objects.get(token=claim.token)
    before = lease.expires_at
    claim.heartbeat_failed.set()
    with pytest.raises(MediaOperationDeferred):
        renew_video_transcode_lease(claim)
    lease.refresh_from_db()
    assert lease.expires_at == before


@pytest.mark.parametrize("requested", list(MediaOperationLeaseType))
@pytest.mark.parametrize("held", list(MediaOperationLeaseType))
@pytest.mark.parametrize("expired", [False, True])
def test_native_gate_matches_operation_matrix(
    requested: MediaOperationLeaseType, held: MediaOperationLeaseType, expired: bool
) -> None:
    from endoreg_db import endoreg_rust_backend as native

    exclusive = {
        MediaOperationLeaseType.TRANSCODE,
        MediaOperationLeaseType.ARTIFACT_WRITE,
    }
    conflicts, barriers, renewable = native.media_lease_policy(requested.value)
    active = not expired or held.value in barriers
    assert (active and held.value in conflicts) == (
        (not expired or held == MediaOperationLeaseType.ARTIFACT_WRITE)
        and (requested in exclusive or held in exclusive)
    )
    assert renewable == (requested not in exclusive)


@pytest.mark.django_db
def test_conflicting_writer_blocks_matching_playback_renewal() -> None:
    video = _create_video()
    stream = create_video_stream_lease(video, file_type="processed")
    assert stream is not None
    original = stream.expires_at
    MediaOperationLease.objects.create(
        video=video,
        lease_type=MediaOperationLease.LEASE_ARTIFACT_WRITE,
        expires_at=timezone.now() - timedelta(seconds=1),
    )
    with pytest.raises(MediaOperationDeferred):
        create_video_stream_lease(video, file_type="processed", ttl_seconds=900)
    stream.refresh_from_db()
    assert stream.expires_at == original
