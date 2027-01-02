"""Reconcile local calendar dates without inferring an electrical clock offset."""

import re
from collections import Counter
from datetime import date, datetime
from zoneinfo import ZoneInfo

from lx_dtypes.models.contracts.electrosurgical_activations import (
    ElectrosurgicalActivationLog,
)

from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.schemas.electrosurgical_activation import RecordingDateMatch
from endoreg_db.schemas.video_storage import VideoRecordingTimeEvidence

# Recorder timestamps may be followed by a clock, sequence number or extension.
_DATE = re.compile(
    r"(?<![0-9])((?:19|20)[0-9]{2})([-_.]?)([0-9]{2})\2([0-9]{2})(?![0-9])"
)


def activation_dates(log: ElectrosurgicalActivationLog) -> set[date]:
    zone = ZoneInfo(log.source_timezone)
    return {row.started_at.astimezone(zone).date() for row in log.activations}


def match_recording_date(
    video: VideoFile, zone: ZoneInfo, dates: set[date]
) -> RecordingDateMatch:
    raw = (video.meta or {}).get("recording_time")
    evidence = (
        VideoRecordingTimeEvidence.model_validate(raw) if raw is not None else None
    )
    start = end = None
    if evidence:
        if evidence.recording_hash != video.raw_video_hash:
            return RecordingDateMatch.CONFLICT
        times = evidence.recording
        if times.recording_started_at:
            start = (
                datetime.fromisoformat(times.recording_started_at)
                .astimezone(zone)
                .date()
            )
        if times.recording_ended_at:
            end = (
                datetime.fromisoformat(times.recording_ended_at).astimezone(zone).date()
            )
    basename = re.split(r"[/\\]", video.original_file_name or "")[-1]
    try:
        labels = {
            date(int(y), int(m), int(d)) for y, _, m, d in _DATE.findall(basename)
        }
    except ValueError:
        return RecordingDateMatch.CONFLICT
    if len(labels) > 1 or (start and labels and start not in labels):
        return RecordingDateMatch.CONFLICT
    day = start or next(iter(labels), None)
    if day is None:
        return RecordingDateMatch.UNAVAILABLE
    last = end if start and end else day
    if not any(day <= value <= last for value in dates):
        return RecordingDateMatch.NO_OVERLAP
    if not start:
        return RecordingDateMatch.FILENAME_ONLY
    return RecordingDateMatch.CONFIRMED if labels else RecordingDateMatch.METADATA_ONLY


def recording_candidates(
    center_id: int, log: ElectrosurgicalActivationLog
) -> dict[str, object]:
    """Report every candidate, never choose the first video on a shared day."""
    dates = activation_dates(log)
    zone = ZoneInfo(log.source_timezone)
    counts: Counter[str] = Counter()
    candidates: list[dict[str, object]] = []
    videos = (
        VideoFile.objects.filter(center_id=center_id)
        .only("id", "raw_video_hash", "original_file_name", "meta")
        .order_by("pk")
    )
    for video in videos.iterator(chunk_size=4):
        status = match_recording_date(video, zone, dates)
        counts[status.value] += 1
        if status in {
            RecordingDateMatch.CONFIRMED,
            RecordingDateMatch.METADATA_ONLY,
            RecordingDateMatch.FILENAME_ONLY,
        }:
            candidates.append(
                {"video_id": video.pk, "recording_date_match": status.value}
            )
    return {"candidates": candidates, "counts": dict(counts)}
