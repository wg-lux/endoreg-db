from typing import TYPE_CHECKING

from django.db import transaction

from endoreg_db import endoreg_rust_backend as native

__all__ = ["_mark_frames_extracted_status"]

if TYPE_CHECKING:
    from endoreg_db.models.media.video.video_file import VideoFile


@transaction.atomic
def _mark_frames_extracted_status(
    video: "VideoFile", extracted_frame_numbers: set[int], status: bool
) -> int:
    """Commit extraction evidence only for a complete batch of existing frames."""
    from endoreg_db.models import Frame, VideoState

    if not extracted_frame_numbers:
        return 0
    state = video.get_or_create_state()
    current = VideoState.objects.select_for_update().get(pk=state.pk)
    matched = Frame.objects.filter(
        video=video, frame_number__in=extracted_frame_numbers
    ).update(is_extracted=status)
    native.validate_frame_batch(
        current.processing_error, status, len(extracted_frame_numbers), matched
    )
    return matched
