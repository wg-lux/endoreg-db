from __future__ import annotations

from typing import Any

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.utils import api_urls


def _media_path(
    route: str,
    identifier: int,
    *,
    detail: int | str | None = None,
    file_type: str | None = None,
    download: bool | None = None,
) -> str:
    return native.build_public_media_url(
        api_urls.ENDOREG_API_PREFIX,
        route,
        f"{identifier}",
        (None if detail is None else f"{detail}", file_type, bool(download)),
    )


def build_video_stream_path(
    video_id: int,
    *,
    file_type: str | None = None,
    download: bool | None = None,
) -> str:
    """
    Return the legacy-compatible video playback URL.

    The endpoint stays stable for lx-annotate and older clients, but the view
    redirects to the processed HLS playlist. Raw video streaming is not exposed.
    """
    return _media_path("video_stream", video_id, file_type=file_type, download=download)


def build_pdf_stream_path(
    pdf_id: int,
    *,
    file_type: str | None = None,
    download: bool | None = None,
) -> str:
    return _media_path("pdf_stream", pdf_id, file_type=file_type, download=download)


def build_patient_timeline_path(
    patient_id: int,
    *,
    patient_examination_id: int | None = None,
) -> str:
    return _media_path("patient_timeline", patient_id, detail=patient_examination_id)


def build_video_frame_stream_path(
    video_id: int,
    frame_number: int,
) -> str:
    return _media_path("video_frame", video_id, detail=frame_number)


def build_video_frame_decoded_stream_path(
    video_id: int,
    frame_number: int,
    *,
    file_type: str,
) -> str:
    return _media_path(
        "video_frame_decoded", video_id, detail=frame_number, file_type=file_type
    )


def build_video_hls_playlist_path(
    video_id: int,
    *,
    file_type: str | None = None,
) -> str:
    return _media_path("hls_playlist", video_id, file_type=file_type)


def build_video_hls_key_path(video_id: int, key_id: str) -> str:
    return _media_path("hls_key", video_id, detail=key_id)


def build_video_hls_segment_base_path(video_id: int, key_id: str) -> str:
    return _media_path("hls_segments", video_id, detail=key_id)


def build_absolute_media_url(
    request: Any | None,
    relative_path: str,
) -> str:
    if request is None:
        return relative_path
    return request.build_absolute_uri(relative_path)
