from pathlib import Path
from uuid import uuid4

import pytest

from endoreg_db.models import Center, Frame, VideoFile
from endoreg_db.services.media.state import update_media_state
from endoreg_db.services.video_files._frames import _mark_frames_extracted_status  # pyright: ignore[reportPrivateUsage]


def _video(*, frame_count: int | None) -> VideoFile:
    center = Center.objects.create(name=f"frame-init-{uuid4().hex[:8]}")
    return VideoFile.objects.create(
        center=center,
        raw_video_hash=f"frame-init-{uuid4().hex}",
        frame_count=frame_count,
    )


@pytest.mark.django_db
def test_initialize_frames_preserves_authoritative_presentation_timestamps() -> None:
    video = _video(frame_count=2)
    video.initialize_frames()
    first_frame = Frame.objects.get(video=video, frame_number=0)
    first_frame.timestamp = 1.25
    first_frame.presentation_timestamp = 125
    first_frame.save(update_fields=["timestamp", "presentation_timestamp"])

    video.initialize_frames(
        [
            Path("frame_0000000.jpg"),
            Path("frame_0000001.jpg"),
        ]
    )

    first_frame.refresh_from_db()
    assert first_frame.timestamp == 1.25
    assert first_frame.presentation_timestamp == 125
    assert first_frame.is_extracted is True
    assert Frame.objects.filter(video=video).count() == 2

    state = video.get_or_create_state()
    assert state.frames_initialized is True
    assert state.frame_count == 2


@pytest.mark.django_db
def test_initialize_frames_resets_state_when_frame_count_is_invalid() -> None:
    video = _video(frame_count=None)
    state = video.get_or_create_state()
    update_media_state(state, changes={"frames_initialized": True, "frame_count": 4})

    video.initialize_frames()

    state.refresh_from_db()
    assert state.frames_initialized is False
    assert state.frame_count is None
    assert Frame.objects.filter(video=video).exists() is False


@pytest.mark.django_db
def test_failed_extraction_rolls_back_new_and_existing_frames() -> None:
    video = _video(frame_count=1)
    video.initialize_frames()
    state = video.get_or_create_state()
    state.mark_processing_failed()
    with pytest.raises(ValueError, match="failed/lost"):
        video.initialize_frames([Path("frame_0.jpg"), Path("frame_1.jpg")])
    state.refresh_from_db()
    assert state.frame_count == 1
    assert not Frame.objects.get(video=video).is_extracted


@pytest.mark.django_db
def test_missing_frame_rolls_back_the_whole_batch() -> None:
    video = _video(frame_count=1)
    video.initialize_frames()
    with pytest.raises(ValueError, match="Incomplete frame"):
        _mark_frames_extracted_status(video, {0, 1}, True)
    assert not Frame.objects.get(video=video).is_extracted


@pytest.mark.django_db
def test_duplicate_frame_numbers_cannot_inflate_initialized_count() -> None:
    video = _video(frame_count=2)
    with pytest.raises(ValueError, match="distinct frame"):
        video.initialize_frames([Path("frame_0.jpg"), Path("frame_0.jpg")])
    assert not Frame.objects.filter(video=video).exists()


@pytest.mark.django_db
def test_failed_video_still_allows_extraction_cleanup() -> None:
    video = _video(frame_count=1)
    video.initialize_frames([Path("frame_0.jpg")])
    video.get_or_create_state().mark_processing_failed()
    assert _mark_frames_extracted_status(video, {0}, False) == 1
    assert not Frame.objects.get(video=video).is_extracted
