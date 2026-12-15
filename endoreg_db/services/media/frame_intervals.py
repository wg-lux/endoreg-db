"""Shared half-open frame interval merging for media and training selection."""

from endoreg_db import endoreg_rust_backend as native


def merge_half_open_frame_intervals(
    intervals: list[tuple[int, int]],
) -> list[tuple[int, int]]:
    """Sort the caller-owned list and merge overlapping or adjacent ranges."""
    sorted_intervals, merged = native.merge_frame_intervals(intervals)
    intervals[:] = sorted_intervals
    return merged
