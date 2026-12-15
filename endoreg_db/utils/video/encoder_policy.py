# pyright: reportPrivateUsage=false, reportUnusedFunction=false
import logging
import subprocess
from typing import Optional

from endoreg_db import endoreg_rust_backend as native

from .executable_discovery import _resolve_ffmpeg_executable

logger = logging.getLogger("ffmpeg_wrapper")

# Global hardware acceleration cache
_nvenc_available = None
_preferred_encoder = None


def _detect_nvenc_support() -> bool:
    """
    Detect if NVIDIA NVENC hardware acceleration is available.

    Returns:
        True if NVENC is available, False otherwise
    """
    ffmpeg_executable = _resolve_ffmpeg_executable()
    if not ffmpeg_executable:
        logger.debug("NVENC detection skipped because ffmpeg is unavailable")
        return False

    try:
        # Test NVENC availability with a minimal command (minimum size for NVENC)
        cmd = [
            ffmpeg_executable,
            "-nostdin",
            "-hide_banner",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=256x256:rate=1",
            "-c:v",
            "h264_nvenc",
            "-preset",
            "p1",
            "-an",
            "-f",
            "null",
            "-",
        ]

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            stdin=subprocess.DEVNULL,
        )

        if result.returncode == 0:
            logger.debug("NVENC h264 encoding test successful")
            return True
        else:
            logger.debug(f"NVENC test failed: {result.stderr}")
            return False

    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        logger.debug(f"NVENC detection failed: {e}")
        return False
    except Exception as e:
        logger.warning(f"Unexpected error during NVENC detection: {e}")
        return False


def _get_preferred_encoder() -> dict[str, str]:
    """
    Get the preferred video encoder configuration based on available hardware.

    Returns:
        Dictionary with encoder configuration
    """
    global _nvenc_available, _preferred_encoder

    if _nvenc_available is None:
        _nvenc_available = _detect_nvenc_support()

    if _preferred_encoder is None:
        _preferred_encoder = _get_encoder_config("nvenc" if _nvenc_available else "cpu")
        if _nvenc_available:
            logger.info("Hardware acceleration: NVENC available")
        else:
            logger.info("Hardware acceleration: NVENC not available, using CPU")

    return _preferred_encoder


def _get_encoder_config(encoder_type: str) -> dict[str, str]:
    return dict(native.ffmpeg_encoder_config(encoder_type))


def _build_encoder_args(
    quality_mode: str = "balanced",
    fallback: bool = False,
    custom_crf: Optional[int] = None,
    encoder_type_override: Optional[str] = None,
) -> tuple[list[str], str]:
    """
    Build encoder command arguments based on available hardware and quality requirements.

    Args:
        quality_mode: 'fast', 'balanced', or 'quality'
        fallback: Whether to use fallback settings for compatibility
        custom_crf: Override quality setting (for backward compatibility)

    Returns:
        Tuple of (encoder_args, encoder_type)
    """
    if encoder_type_override is None:
        encoder = _get_preferred_encoder()
        effective_encoder_type = encoder["type"]
    else:
        encoder = _get_encoder_config(encoder_type_override)
        effective_encoder_type = encoder_type_override

    return native.ffmpeg_encoder_arguments(
        effective_encoder_type, quality_mode, fallback, encoder, custom_crf
    )
