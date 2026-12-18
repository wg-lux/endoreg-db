# pyright: reportPrivateUsage=false, reportUnusedFunction=false
import logging
from enum import Enum
from pathlib import Path

from endoreg_db import endoreg_rust_backend as native

logger = logging.getLogger("ffmpeg_wrapper")


class TimestampRepairMode(str, Enum):
    NONE = "none"
    GENERATE_PTS = "generate_pts"
    IGNORE_DTS = "ignore_dts"
    RESET_TO_ZERO = "reset_to_zero"


class FFprobeInputPolicy(str, Enum):
    DEFAULT = "default"
    TRUSTED_LOCAL_HLS = "trusted_local_hls"


_TIMESTAMP_REPAIR_SEQUENCE = (
    TimestampRepairMode.GENERATE_PTS,
    TimestampRepairMode.IGNORE_DTS,
    TimestampRepairMode.RESET_TO_ZERO,
)


def _timestamp_repair_input_args(mode: TimestampRepairMode) -> list[str]:
    return native.ffmpeg_timestamp_repair_input_args(str.__str__(mode))


def _timestamp_repair_output_args(mode: TimestampRepairMode) -> list[str]:
    return native.ffmpeg_timestamp_repair_output_args(str.__str__(mode))


def _build_transcode_command(
    *,
    ffmpeg_executable: str,
    input_path: Path,
    output_path: Path,
    encoder_args: list[str],
    audio_codec: str,
    audio_bitrate: str,
    extra_args: list[str] | None,
    timestamp_repair_mode: TimestampRepairMode,
) -> list[str]:
    # Retain the legacy parameters at the API boundary while enforcing the
    # repository-wide invariant that generated media never contains audio.
    _ = audio_codec, audio_bitrate
    return native.ffmpeg_transcode_command(
        ffmpeg_executable,
        str(input_path),
        str(output_path),
        encoder_args,
        extra_args or [],
        str.__str__(timestamp_repair_mode),
    )


def _build_filter_transcode_command(
    *,
    ffmpeg_executable: str,
    input_path: Path,
    output_path: Path,
    encoder_args: list[str],
    extra_args: list[str],
) -> list[str]:
    return native.ffmpeg_filter_transcode_command(
        ffmpeg_executable, str(input_path), str(output_path), encoder_args, extra_args
    )


def _build_ffprobe_stream_info_command(
    *,
    ffprobe_executable: str,
    file_path: Path,
    input_policy: FFprobeInputPolicy = FFprobeInputPolicy.DEFAULT,
) -> list[str]:
    return native.ffprobe_stream_info_command(
        ffprobe_executable, str(file_path), str.__str__(input_policy)
    )


def _build_extract_frames_command(
    *,
    ffmpeg_executable: str,
    video_path: Path,
    output_pattern: Path,
    quality: int,
    fps: float | None,
    ext: str,
) -> list[str]:
    return native.ffmpeg_extract_frames_command(
        ffmpeg_executable,
        str(video_path),
        str(output_pattern),
        ext,
        quality,
        f"{fps}" if fps is not None else None,
    )


def _build_extract_frame_range_command(
    *,
    ffmpeg_executable: str,
    video_path: Path,
    output_pattern: Path,
    start_frame: int,
    end_frame: int,
    quality: int,
    ext: str,
) -> list[str]:
    return native.ffmpeg_extract_frame_range_command(
        ffmpeg_executable,
        str(video_path),
        str(output_pattern),
        f"{start_frame}",
        f"{end_frame - 1}",
        ext,
        quality,
    )


def _update_or_append_ffmpeg_arg(args: list[str], key: str, value: str) -> None:
    """Set an FFmpeg key/value option without assuming the value already exists."""
    try:
        index = args.index(key)
    except ValueError:
        args.extend([key, value])
        return

    value_index = index + 1
    if value_index >= len(args):
        logger.error("Missing value for %s argument. Appending required value.", key)
        args.append(value)
        return

    if args[value_index] != value:
        logger.warning(
            "Overriding existing %s '%s' with '%s'",
            key,
            args[value_index],
            value,
        )
        args[value_index] = value
