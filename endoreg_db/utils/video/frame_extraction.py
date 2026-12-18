# pyright: reportPrivateUsage=false, reportUnusedFunction=false
import logging
import subprocess
from bisect import bisect_right
from fractions import Fraction
from pathlib import Path
import numpy as np
from PIL import Image

from ..transcode_execution import get_stream_info
import cv2
from tqdm import tqdm

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.utils.file_operations import (
    atomic_move_file,
    ensure_directory,
    safe_rmtree,
    safe_unlink_file,
)

from .command_construction import (
    _build_extract_frame_range_command,
    _build_extract_frames_command,
)
from .executable_discovery import (
    _resolve_ffmpeg_executable,
    _resolve_ffprobe_executable,
)

logger = logging.getLogger("ffmpeg_wrapper")


def _resolve_frame_dimensions(
    width: int | None, height: int | None, frame_path: Path
) -> tuple[int, int]:
    if width is not None and height is not None:
        return width, height
    first_frame = cv2.imread(str(frame_path))
    if first_frame is None:
        raise OSError(f"Could not read first frame: {frame_path}")
    resolved_width = int(first_frame.shape[1])
    resolved_height = int(first_frame.shape[0])
    if resolved_width <= 0 or resolved_height <= 0:
        raise ValueError("frame dimensions must be > 0")
    return resolved_width, resolved_height


def assemble_video_from_frames(
    frame_paths: list[Path],
    output_path: Path,
    fps: float,
    width: int | None = None,
    height: int | None = None,
) -> Path | None:
    """
    Assembles a video from a list of frame image paths using cv2.VideoWriter.
    Determines dimensions from the first frame if not provided.
    """
    if not frame_paths:
        logger.error("No frame paths provided for video assembly.")
        return None

    if width is None or height is None:
        try:
            width, height = _resolve_frame_dimensions(width, height, frame_paths[0])
            logger.info(
                "Determined video dimensions from first frame: %dx%d", width, height
            )
        except Exception as e:
            logger.exception(
                "Error reading first frame to determine dimensions: %s",
                e,
                exc_info=True,
            )
            return None

    fourcc = cv2.VideoWriter.fourcc(*"mp4v")
    ensure_directory(output_path.parent)
    assert width is not None
    assert height is not None
    video_writer = cv2.VideoWriter(str(output_path), fourcc, fps, (width, height))

    if not video_writer.isOpened():
        logger.error("Could not open video writer for path: %s", output_path)
        return None

    logger.info(
        "Assembling video %s from %d frames...", output_path.name, len(frame_paths)
    )
    try:
        for frame_path in tqdm(frame_paths, desc=f"Assembling {output_path.name}"):
            frame = cv2.imread(str(frame_path))
            if frame is None:
                logger.warning("Could not read frame %s, skipping.", frame_path)
                continue
            # Ensure frame dimensions match - resize if necessary (or log error)
            if frame.shape[1] != width or frame.shape[0] != height:
                logger.warning(
                    f"Frame {frame_path} has dimensions {frame.shape[1]}x{frame.shape[0]}, expected {width}x{height}. Resizing."
                )
                frame = cv2.resize(frame, (width, height))
            video_writer.write(frame)
    finally:
        video_writer.release()
        logger.info("Finished assembling video: %s", output_path)

    return output_path


def extract_frames(
    video_path: Path,
    output_dir: Path,
    quality: int,
    ext: str = "jpg",
    fps: float | None = None,
) -> list[Path]:
    """
    Extracts frames from a video file using FFmpeg.

    Args:
        video_path: Path to the input video file.
        output_dir: Directory to save the extracted frames.
        quality: Quality factor for JPEG extraction (1-31, lower is better).
        ext: Output frame image extension (e.g., 'jpg', 'png').
        fps: Optional frames per second to extract. If None, extracts all frames.

    Returns:
        A list of Path objects for the extracted frames.
    """
    # Resolve ffmpeg executable with multiple fallbacks
    ffmpeg_executable = _resolve_ffmpeg_executable()
    if not ffmpeg_executable:
        error_msg = "ffmpeg command not found. Ensure FFmpeg is installed and in the system's PATH."
        logger.error(error_msg)
        raise FileNotFoundError(error_msg)

    ensure_directory(output_dir)
    output_pattern = output_dir / f"frame_%07d.{ext}"

    cmd: list[str] = _build_extract_frames_command(
        ffmpeg_executable=ffmpeg_executable,
        video_path=video_path,
        output_pattern=output_pattern,
        quality=quality,
        fps=fps,
        ext=ext,
    )

    logger.info("Running FFmpeg command: %s", " ".join(cmd))
    try:
        # Use subprocess.run for better error handling
        result = subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        logger.debug("FFmpeg stdout:\n%s", result.stdout)
        logger.debug("FFmpeg stderr:\n%s", result.stderr)
        logger.info("FFmpeg frame extraction completed successfully.")
    except FileNotFoundError as exc:
        # This might be redundant now but kept for safety
        error_msg = f"ffmpeg command not found at '{ffmpeg_executable}'. Ensure FFmpeg is installed and in the system's PATH."
        logger.exception(error_msg)
        raise FileNotFoundError(error_msg) from exc
    except subprocess.CalledProcessError as e:
        logger.exception("FFmpeg command failed with exit code %d.", e.returncode)
        logger.exception("FFmpeg stderr:\n%s", e.stderr)
        logger.exception("FFmpeg stdout:\n%s", e.stdout)
        # Return empty list on error as frames were likely not created correctly
        return []
    except Exception:
        logger.exception("An unexpected error occurred during FFmpeg execution")
        return []

    # Collect paths of extracted frames
    extracted_files: list[Path] = sorted(output_dir.glob(f"frame_*.{ext}"))
    return extracted_files


def extract_frame_range(
    video_path: Path,
    output_dir: Path,
    start_frame: int,
    end_frame: int,  # Exclusive end frame number
    quality: int,
    ext: str = "jpg",
) -> list[Path]:
    """
    Extracts a specific range of frames from a video using FFmpeg.

    Frames from start_frame (inclusive) to end_frame (exclusive) are saved as images
    in the output directory, following the naming pattern 'frame_%07d.ext'. The
    function ensures only the requested frames are returned, and cleans up partial
    results on failure.

    Args:
        video_path: Path to the input video file.
        output_dir: Directory where extracted frames will be saved.
        start_frame: Index of the first frame to extract (inclusive, 0-based).
        end_frame: Index at which to stop extraction (exclusive, 0-based).
        quality: JPEG quality factor (1-31, lower is better).
        ext: File extension for output images (e.g., 'jpg', 'png').

    Returns:
        list of Paths to the extracted frame image files within the specified range.

    Raises:
        FileNotFoundError: If the FFmpeg executable is not found.
        ValueError: If start_frame is greater than or equal to end_frame.
        RuntimeError: If FFmpeg fails to extract the requested frames.
    """
    if start_frame >= end_frame:
        logger.warning(
            "extract_frame_range called with start_frame (%d) >= end_frame (%d). No frames to extract.",
            start_frame,
            end_frame,
        )
        return []

    ffmpeg_executable = _resolve_ffmpeg_executable()
    if not ffmpeg_executable:
        error_msg = "ffmpeg command not found. Ensure FFmpeg is installed and in the system's PATH."
        logger.error(error_msg)
        raise FileNotFoundError(error_msg)

    ensure_directory(output_dir)
    # Use a consistent naming convention, matching extract_frames
    output_pattern = output_dir / f"frame_%07d.{ext}"

    cmd = _build_extract_frame_range_command(
        ffmpeg_executable=ffmpeg_executable,
        video_path=video_path,
        output_pattern=output_pattern,
        start_frame=start_frame,
        end_frame=end_frame,
        quality=quality,
        ext=ext,
    )

    logger.info("Running FFmpeg command for frame range extraction: %s", " ".join(cmd))
    try:
        result = subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        logger.debug("FFmpeg stdout:\n%s", result.stdout)
        logger.debug("FFmpeg stderr:\n%s", result.stderr)
        logger.info("FFmpeg frame range extraction completed successfully.")
    except FileNotFoundError as exc:
        error_msg = f"ffmpeg command not found at '{ffmpeg_executable}'. Ensure FFmpeg is installed and in the system's PATH."
        logger.exception(error_msg)
        raise FileNotFoundError(error_msg) from exc
    except subprocess.CalledProcessError as e:
        logger.exception("FFmpeg command failed with exit code %d.", e.returncode)
        logger.exception("FFmpeg stderr:\n%s", e.stderr)
        logger.exception("FFmpeg stdout:\n%s", e.stdout)
        # Clean up potentially partially created files in the target directory within the expected range
        logger.warning(
            "Attempting cleanup of potentially incomplete frames in %s", output_dir
        )
        for i in range(start_frame, end_frame):
            potential_file = output_dir / f"frame_{i:07d}.{ext}"
            if potential_file.exists():
                try:
                    safe_unlink_file(potential_file, missing_ok=True)
                except OSError as unlink_err:
                    logger.exception(
                        "Failed to delete potential frame %s during cleanup: %s",
                        potential_file,
                        unlink_err,
                    )
        stderr = e.stderr or ""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")

        raise RuntimeError(
            f"FFmpeg frame range extraction failed for {video_path}; "
            f"frames=[{start_frame}, {end_frame}), "
            f"exit_code={e.returncode}.\n"
            f"FFmpeg stderr:\n{stderr.strip()[-8000:] or '<empty>'}"
        ) from e
    except Exception as e:
        logger.exception(
            "An unexpected error occurred during FFmpeg execution: %s", e, exc_info=True
        )
        raise RuntimeError(
            f"Unexpected error during FFmpeg frame range extraction for {video_path}"
        ) from e

    # Collect paths of extracted frames matching the pattern and expected range
    # FFmpeg might create files outside the exact range depending on version/flags,
    # so filter explicitly.
    extracted_files: list[Path] = []
    for i in range(start_frame, end_frame):
        frame_file = output_dir / f"frame_{i:07d}.{ext}"
        if frame_file.exists():
            extracted_files.append(frame_file)
        else:
            # This might happen if ffmpeg fails silently for some frames or if the video ends early.
            logger.warning(
                "Expected frame file %s not found after extraction.", frame_file
            )

    logger.info(
        "Found %d extracted frame files in range [%d, %d) for video %s.",
        len(extracted_files),
        start_frame,
        end_frame,
        video_path.name,
    )
    return extracted_files


# Bounds one ``select`` expression so the FFmpeg argument stays far below the
# operating-system argument-length limit for highly fragmented selections.
_MAX_SELECTED_RUNS_PER_PASS = 256


def extract_selected_frames(
    video_path: Path,
    output_dir: Path,
    *,
    frame_numbers: list[int],
    quality: int,
    ext: str = "jpg",
) -> list[Path]:
    """Extract only the requested zero-based decode indices.

    Unlike ``extract_frame_range``, frames between the requested indices are
    decoded but never encoded or written. Each output is named
    ``frame_<decode index>.<ext>`` so callers keep the frame-number mapping.
    Contiguous indices are grouped into ``between`` runs; very fragmented
    selections are split into several bounded decode passes.

    Raises:
        ValueError: If ``frame_numbers`` is empty or contains negative values.
        FileNotFoundError: If the FFmpeg executable is not found.
        RuntimeError: If FFmpeg fails or does not produce every requested frame.
    """
    if not frame_numbers:
        raise ValueError("extract_selected_frames requires at least one frame")
    requested = sorted(set(frame_numbers))
    runs = native.selected_frame_runs(requested)

    ffmpeg_executable = _resolve_ffmpeg_executable()
    if not ffmpeg_executable:
        raise FileNotFoundError(
            "ffmpeg command not found. Ensure FFmpeg is installed and in PATH."
        )

    ensure_directory(output_dir)
    extracted: list[Path] = []
    for pass_index in range(0, len(runs), _MAX_SELECTED_RUNS_PER_PASS):
        pass_runs = runs[pass_index : pass_index + _MAX_SELECTED_RUNS_PER_PASS]
        pass_frame_numbers = [
            frame_number
            for start, end in pass_runs
            for frame_number in range(start, end + 1)
        ]
        staging_dir = ensure_directory(output_dir / f"selected_pass_{pass_index:07d}")
        try:
            extracted.extend(
                _run_selected_frames_pass(
                    ffmpeg_executable,
                    video_path,
                    staging_dir=staging_dir,
                    output_dir=output_dir,
                    runs=pass_runs,
                    frame_numbers=pass_frame_numbers,
                    quality=quality,
                    ext=ext,
                )
            )
        finally:
            safe_rmtree(staging_dir, missing_ok=True)

    logger.info(
        "Selected frame extraction wrote %d frames in %d pass(es) for %s",
        len(extracted),
        -(-len(runs) // _MAX_SELECTED_RUNS_PER_PASS),
        video_path.name,
    )
    return extracted


def _build_extract_selected_frames_command(
    *,
    ffmpeg_executable: str,
    video_path: Path,
    output_pattern: Path,
    runs: list[tuple[int, int]],
    quality: int,
    ext: str,
) -> list[str]:
    """Decode once and encode only the selected zero-based decode indices.

    ``-fps_mode passthrough`` keeps one output image per selected decoded
    frame, so variable-frame-rate media is neither duplicated nor dropped.
    ``-frames:v`` stops decoding after the last selected frame.
    """
    return native.ffmpeg_extract_selected_frames_command(
        ffmpeg_executable,
        str(video_path),
        str(output_pattern),
        native.selected_frame_select_expression(runs),
        str(sum(end - start + 1 for start, end in runs)),
        ext,
        quality,
    )


def _run_selected_frames_pass(
    ffmpeg_executable: str,
    video_path: Path,
    *,
    staging_dir: Path,
    output_dir: Path,
    runs: list[tuple[int, int]],
    frame_numbers: list[int],
    quality: int,
    ext: str,
) -> list[Path]:
    command = _build_extract_selected_frames_command(
        ffmpeg_executable=ffmpeg_executable,
        video_path=video_path,
        output_pattern=staging_dir / f"selected_%07d.{ext}",
        runs=runs,
        quality=quality,
        ext=ext,
    )
    try:
        subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError as exc:
        stderr = str(exc.stderr or "").strip()[-8000:] or "<empty>"
        raise RuntimeError(
            f"FFmpeg selected frame extraction failed for {video_path}; "
            f"exit_code={exc.returncode}.\nFFmpeg stderr:\n{stderr}"
        ) from exc

    # FFmpeg writes selected frames in decode order, numbered from zero, so
    # the n-th staged image is the n-th requested decode index.
    staged = sorted(staging_dir.glob(f"selected_*.{ext}"))
    if len(staged) != len(frame_numbers):
        raise RuntimeError(
            "Selected frame extraction did not produce every requested frame for "
            f"{video_path}: expected={len(frame_numbers)} actual={len(staged)}"
        )

    moved: list[Path] = []
    for staged_path, frame_number in zip(staged, frame_numbers, strict=True):
        target = output_dir / f"frame_{frame_number:07d}.{ext}"
        atomic_move_file(source=staged_path, destination=target)
        moved.append(target)
    return moved


def _probe_container_start_seconds(video_path: Path | str) -> Fraction:
    """Return the container start time FFmpeg adds to every input ``-ss`` value."""
    ffprobe_executable = _resolve_ffprobe_executable()
    if not ffprobe_executable:
        raise FileNotFoundError(
            "ffprobe command not found. Ensure FFmpeg is installed and in PATH."
        )
    try:
        completed = subprocess.run(
            [
                ffprobe_executable,
                "-v",
                "error",
                "-show_entries",
                "format=start_time",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(video_path),
            ],
            check=True,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"FFprobe could not read the container start time of {video_path}"
        ) from exc
    raw_start = completed.stdout.strip()
    try:
        return Fraction(raw_start)
    except ValueError as exc:
        raise RuntimeError(
            f"Container start time of {video_path} is unavailable: {raw_start!r}"
        ) from exc


# FFmpeg rejects deeply nested sums of equality expressions (128 terms on FFmpeg 9).
_MAX_TIMESTAMP_BATCH = 64


def extract_frames_by_presentation_timestamp(
    video_path: Path | str,
    output_dir: Path,
    presentation_timestamps: list[int],
    time_base_num: int,
    time_base_den: int,
    quality: int,
    ext: str = "jpg",
) -> list[Path]:
    """Extract sparse frames by exact video-stream presentation timestamp."""
    from endoreg_db.utils.video.timeline import (
        presentation_timestamp_fraction,
        validate_stream_time_base,
    )

    if not presentation_timestamps:
        return []
    validate_stream_time_base(time_base_num, time_base_den)
    instants = {
        timestamp: presentation_timestamp_fraction(
            timestamp, time_base_num, time_base_den
        )
        for timestamp in presentation_timestamps
    }
    timestamps = sorted(instants)

    ffmpeg_executable = _resolve_ffmpeg_executable()
    if not ffmpeg_executable:
        raise FileNotFoundError(
            "ffmpeg command not found. Ensure FFmpeg is installed and in PATH."
        )
    # Persisted timestamps are absolute stream ticks, while FFmpeg interprets
    # input ``-ss`` relative to the container start time.
    container_start_seconds = _probe_container_start_seconds(video_path)
    ensure_directory(output_dir)
    outputs = [output_dir / f"frame_{i:07d}.{ext}" for i in range(len(timestamps))]
    if any(path.exists(follow_symlinks=False) for path in outputs):
        raise FileExistsError("Timestamp extraction requires unused output paths")

    # Share a keyframe seek for nearby ticks. Bound both the filter size and
    # the decode span so distant annotations do not require a full video scan.
    index = 0
    while index < len(timestamps):
        presentation_timestamp = timestamps[index]
        stop = bisect_right(
            timestamps,
            presentation_timestamp + time_base_den // time_base_num,
            index,
            min(index + _MAX_TIMESTAMP_BATCH, len(timestamps)),
        )
        batch = timestamps[index:stop]
        selection = "+".join(f"eq(pts\\,{tick})" for tick in batch)
        seek_seconds = max(
            Fraction(0),
            instants[presentation_timestamp] - container_start_seconds,
        )
        command = [
            ffmpeg_executable,
            "-nostdin",
            "-hide_banner",
            # Keyframe seeking without a rounding-sensitive trim; the exact
            # ``select`` filter below alone decides which frame is written.
            "-noaccurate_seek",
            "-ss",
            f"{float(seek_seconds):.9f}",
            "-copyts",
            "-i",
            str(video_path),
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-vf",
            f"trim=end_pts={batch[-1] + 1},select='{selection}'",
            "-frames:v",
            str(len(batch)),
            "-start_number",
            str(index),
            "-fps_mode",
            "passthrough",
            *native.ffmpeg_frame_image_encoder_args(ext, quality),
            "-n",
            str(output_dir / f"frame_%07d.{ext}"),
        ]
        try:
            subprocess.run(
                command,
                check=True,
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                "FFmpeg presentation-timestamp extraction failed for "
                f"{video_path} at PTS {presentation_timestamp}"
            ) from exc

        for tick, output in zip(batch, outputs[index:stop], strict=True):
            if not output.is_file() or not output.stat().st_size:
                raise RuntimeError(
                    f"Incomplete presentation-timestamp extraction for batch "
                    f"starting at PTS {presentation_timestamp} (output slot {tick})"
                )
        index = stop
    return outputs


def extract_selected_frames_streamed(
    video_path: Path,
    output_dir: Path,
    *,
    frame_numbers: list[int],
    quality: int,
    ext: str = "jpg",
    fps: float | None = None,
) -> dict[int, Path]:
    """
    Extract selected sampled frame numbers in one FFmpeg pass.

    Frame indices correspond to the output of the fps filter,
    preserving the previous frame-number mapping.
    """
    ffmpeg_executable = _resolve_ffmpeg_executable()
    if not ffmpeg_executable:
        raise FileNotFoundError(
            "ffmpeg command not found. Ensure FFmpeg is installed and in PATH."
        )

    requested_numbers = sorted({int(n) for n in frame_numbers if int(n) >= 0})
    if not requested_numbers:
        return {}

    ensure_directory(output_dir)

    requested_set = set(requested_numbers)
    max_requested = requested_numbers[-1]

    stream_info = get_stream_info(video_path)
    if not stream_info or "streams" not in stream_info:
        raise RuntimeError(f"Could not read video stream info for {video_path}")

    streams = stream_info["streams"]
    video_stream = next(
        (
            stream
            for stream in (streams if isinstance(streams, list) else [])
            if isinstance(stream, dict) and stream.get("codec_type") == "video"
        ),
        None,
    )
    if video_stream is None:
        raise RuntimeError(f"No video stream found in {video_path}")

    width = video_stream.get("width")
    height = video_stream.get("height")
    if not isinstance(width, int) or not isinstance(height, int):
        raise RuntimeError(f"Video stream has no frame dimensions: {video_path}")
    frame_size = width * height * 3

    filters: list[str] = []
    if fps is not None:
        filters.append(f"fps={fps}")
    filters.append("format=rgb24")

    command = [
        ffmpeg_executable,
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(video_path),
        "-vf",
        ",".join(filters),
        "-an",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "pipe:1",
    ]

    logger.info(
        "Running streamed extraction: video=%s requested=%d fps=%s",
        video_path,
        len(requested_numbers),
        fps,
    )

    process = subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=10**8,
    )

    if process.stdout is None:
        process.kill()
        process.wait()
        raise RuntimeError("FFmpeg stdout pipe was not created")

    extracted: dict[int, Path] = {}
    sampled_index = 0

    try:
        while True:
            raw = process.stdout.read(frame_size)

            if not raw:
                break

            if len(raw) != frame_size:
                raise RuntimeError(
                    f"Incomplete raw frame: expected={frame_size}, got={len(raw)}"
                )

            if sampled_index in requested_set:
                array = np.frombuffer(raw, dtype=np.uint8).reshape((height, width, 3))

                image = Image.fromarray(array, mode="RGB")

                output_path = output_dir / f"selected_{sampled_index:07d}.{ext}"

                save_kwargs: dict[str, int] = {}

                if ext.lower() in {"jpg", "jpeg"}:
                    save_kwargs["quality"] = max(
                        1, min(95, int((32 - quality) / 31 * 95))
                    )
                    save_kwargs["subsampling"] = 0

                image.save(output_path, format=None, **save_kwargs)
                extracted[sampled_index] = output_path

                if len(extracted) == len(requested_set):
                    break

            sampled_index += 1

            if sampled_index > max_requested:
                break

        if process.poll() is None:
            process.terminate()

        try:
            _, stderr_bytes = process.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            _, stderr_bytes = process.communicate()

        stderr = (stderr_bytes or b"").decode("utf-8", errors="replace")

        if process.returncode not in (0, -15, -9):
            raise RuntimeError(f"FFmpeg streamed extraction failed: {stderr}")

    finally:
        if process.poll() is None:
            process.kill()
            process.wait()

    missing = sorted(requested_set - set(extracted))

    if missing:
        raise RuntimeError(
            f"Streamed extraction missing {len(missing)} frames. "
            f"First missing: {missing[:20]}"
        )

    logger.info(
        "Streamed extraction completed: %d/%d frames",
        len(extracted),
        len(requested_set),
    )

    return extracted
