"""Pure canonical frame/time rules shared by Django and standalone media tools."""

from __future__ import annotations

from dataclasses import dataclass
from collections.abc import Mapping
from fractions import Fraction

from endoreg_db import endoreg_rust_backend as native


class VideoTimelineMappingError(ValueError):
    """Raised when frame and time coordinates cannot be mapped safely."""


def validate_stream_time_base(time_base_num: int, time_base_den: int) -> None:
    """Require the exact positive integer clock shared by persisted frame ticks."""
    try:
        native.validate_timeline_clock_base((time_base_num, time_base_den))
    except ValueError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


def presentation_timestamp_fraction(
    tick: int, time_base_num: int, time_base_den: int
) -> Fraction:
    """Project a presentation timestamp without rounding before clock arithmetic."""
    try:
        parts = native.presentation_tick_fraction_parts(
            (tick, time_base_num, time_base_den)
        )
    except ValueError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc
    return Fraction(*parts)


def presentation_timestamp_seconds(
    tick: int, time_base_num: int, time_base_den: int
) -> float:
    """Convert exact stream ticks to validated presentation seconds at the edge."""
    try:
        return native.presentation_tick_seconds((tick, time_base_num, time_base_den))
    except ValueError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


def validate_presentation_timestamp_seconds(
    tick: int, time_base_num: int, time_base_den: int, seconds: float
) -> float:
    """Check persisted decimal seconds against the exact frame's stream clock.

    Decoder seconds may be rounded to microseconds; that serialization tolerance
    does not select another frame or establish transformation ancestry.
    """
    actual = validate_timestamp_seconds(seconds)
    try:
        return native.validate_timeline_decoder_seconds(
            actual, (tick, time_base_num, time_base_den)
        )
    except ValueError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


def frame_durations(
    timestamps: Mapping[int, float],
    *,
    terminal_frame_number: int | None = None,
    terminal_timestamp: float | None = None,
) -> dict[int, float]:
    """Return observed positive adjacent-frame durations; missing timing stays absent."""
    terminal: dict[int, float] = {}
    if terminal_frame_number is not None and terminal_timestamp is not None:
        terminal[terminal_frame_number] = terminal_timestamp
    return native.observed_adjacent_frame_durations(dict(timestamps), terminal)


@dataclass(frozen=True, slots=True)
class VideoTimelineMapping:
    """Metadata required for a frame/time conversion.

    Persisted presentation timestamps are supplied per operation so callers can
    load either one boundary, two neighboring boundaries, or a bulk set without
    forcing a particular persistence strategy into the conversion rules.
    """

    fps: float | None
    frame_count: int | None
    duration_seconds: float | None
    requires_persisted_pts: bool
    first_timestamp_seconds: float = 0.0

    @property
    def end_timestamp_seconds(self) -> float | None:
        return native.scalar_timeline_end_timestamp(_native_mapping_arguments(self))

    def __post_init__(self) -> None:
        try:
            native.validate_scalar_timeline_mapping(_native_mapping_arguments(self))
        except native.NativeTimelineError as exc:
            raise VideoTimelineMappingError(str(exc)) from exc


def _native_mapping_arguments(
    mapping: VideoTimelineMapping,
) -> tuple[float | None, int | None, float | None, bool, float]:
    return (
        mapping.fps,
        mapping.frame_count,
        mapping.duration_seconds,
        mapping.requires_persisted_pts,
        mapping.first_timestamp_seconds,
    )


def frame_number_to_seconds(
    mapping: VideoTimelineMapping,
    frame_number: int,
    *,
    persisted_timestamp: float | None,
) -> float:
    """Resolve a frame boundary, preferring its persisted presentation time."""
    try:
        return native.scalar_frame_number_to_seconds(
            _native_mapping_arguments(mapping), frame_number, persisted_timestamp
        )
    except native.NativeTimelineError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


def seconds_to_frame_number(
    mapping: VideoTimelineMapping,
    timestamp_seconds: float,
    *,
    neighboring_timestamps: Mapping[int, float],
) -> int:
    """Resolve a timestamp to its nearest known or calculated frame boundary."""
    try:
        return native.scalar_seconds_to_frame_number(
            _native_mapping_arguments(mapping),
            timestamp_seconds,
            neighboring_timestamps,
        )
    except native.NativeTimelineError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


def validate_frame_number(mapping: VideoTimelineMapping, frame_number: int) -> None:
    """Validate a frame coordinate before a caller performs persistence I/O."""
    try:
        native.validate_scalar_timeline_frame_number(
            _native_mapping_arguments(mapping), frame_number
        )
    except native.NativeTimelineError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


def validate_display_frame_number(frame_number: int, frame_count: int) -> None:
    """Require a decodable ordinal; the exclusive terminal is never an image."""
    try:
        native.validate_scalar_display_frame_number(frame_number, frame_count)
    except native.NativeTimelineError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


def validate_persisted_frame_timestamp(
    mapping: VideoTimelineMapping, frame_number: int, timestamp_seconds: float
) -> float:
    """Enforce the same display and terminal bounds as the native timeline index."""
    try:
        return native.validate_scalar_persisted_timestamp(
            _native_mapping_arguments(mapping), frame_number, timestamp_seconds
        )
    except native.NativeTimelineError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


def validate_timestamp_seconds(timestamp_seconds: float) -> float:
    """Normalize and validate a timestamp before persistence I/O."""
    try:
        return native.validate_scalar_timestamp(timestamp_seconds)
    except native.NativeTimelineError as exc:
        raise VideoTimelineMappingError(str(exc)) from exc


__all__ = [
    "VideoTimelineMapping",
    "VideoTimelineMappingError",
    "frame_number_to_seconds",
    "seconds_to_frame_number",
    "validate_frame_number",
    "validate_display_frame_number",
    "validate_timestamp_seconds",
    "validate_stream_time_base",
    "presentation_timestamp_fraction",
    "presentation_timestamp_seconds",
    "validate_presentation_timestamp_seconds",
    "validate_persisted_frame_timestamp",
    "frame_durations",
]
