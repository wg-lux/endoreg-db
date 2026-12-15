"""Shared safety boundary for PyTorch checkpoint deserialization."""

from collections.abc import Generator
from contextlib import contextmanager
from threading import RLock

import torch
from packaging.version import Version

_checkpoint_lock = RLock()


@contextmanager
def restricted_checkpoint() -> Generator[None, None, None]:
    # CVE-2025-32434 bypasses weights_only on older PyTorch versions.
    if Version(torch.__version__) < Version("2.6.0"):
        raise RuntimeError("Restricted checkpoint loading requires PyTorch >= 2.6.0")
    # PyTorch's temporary safe_globals allowlist is shared across threads.
    with _checkpoint_lock:
        yield
