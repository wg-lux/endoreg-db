from __future__ import annotations

import errno
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.utils.rust_backend import copy_file_descriptor_to_path


def test_copy_file_descriptor_to_path_matches_source_bytes(tmp_path: Path) -> None:
    source_path = tmp_path / "source.bin"
    target_path = tmp_path / "target.bin"
    payload = (b"0123456789abcdef" * 8192) + b"tail"
    source_path.write_bytes(payload)

    with source_path.open("rb") as source:
        copied = copy_file_descriptor_to_path(
            source_fd=source.fileno(), target_path=target_path, chunk_size=4096
        )

    assert copied == len(payload)
    assert target_path.read_bytes() == payload


def test_closed_descriptor_does_not_truncate_target(tmp_path: Path) -> None:
    target_path = tmp_path / "target.bin"
    target_path.write_bytes(b"existing content")
    with target_path.open("rb") as source:
        descriptor = source.fileno()

    with pytest.raises(OSError, match=f"os error {errno.EBADF}"):
        native.copy_file_descriptor_to_path(descriptor, target_path)

    assert target_path.read_bytes() == b"existing content"


def test_parallel_copies_with_independent_handles(tmp_path: Path) -> None:
    source_path = tmp_path / "source.bin"
    payload = b"parallel copy" * 8192
    source_path.write_bytes(payload)

    def copy(index: int) -> tuple[int, bytes]:
        target_path = tmp_path / f"target-{index}.bin"
        with source_path.open("rb") as source:
            copied = native.copy_file_descriptor_to_path(source.fileno(), target_path)
        return copied, target_path.read_bytes()

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(copy, range(4))) == [(len(payload), payload)] * 4
