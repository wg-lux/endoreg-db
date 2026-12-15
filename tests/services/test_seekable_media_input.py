from __future__ import annotations

from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from http.client import IncompleteRead
from io import BytesIO
from pathlib import Path
import threading
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import pytest

from endoreg_db.services.streaming.seekable_media_input import (
    serve_seekable_media_input,
)
from endoreg_db.utils.encryption.encrypted import EncryptedStorage
from endoreg_db.utils.file_operations import atomic_report_source_snapshot


class _RangeStorage:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.calls: list[tuple[int, int]] = []

    def get_plaintext_size(self, name: str) -> int:
        assert name == "video.mp4"
        return len(self.payload)

    def iter_decrypted_range(
        self,
        name: str,
        *,
        start: int,
        end: int,
        chunk_size: int,
    ) -> Iterable[bytes]:
        assert name == "video.mp4"
        self.calls.append((start, end))
        yield self.payload[start : end + 1]


class _FieldFile:
    name = "video.mp4"

    def __init__(self, storage: _RangeStorage | EncryptedStorage) -> None:
        self.storage = storage


@pytest.mark.unit
def test_seekable_media_input_serves_only_requested_plaintext_range() -> None:
    storage = _RangeStorage(b"0123456789abcdef")
    field_file = _FieldFile(storage)

    with serve_seekable_media_input(field_file) as media_input:
        request = Request(media_input.url, headers={"Range": "bytes=4-8"})
        with urlopen(request, timeout=2) as response:
            assert response.status == 206
            assert response.headers["Content-Range"] == "bytes 4-8/16"
            assert response.read() == b"45678"

    assert storage.calls == [(4, 8)]


@pytest.mark.unit
def test_seekable_media_input_rejects_unknown_token() -> None:
    storage = _RangeStorage(b"0123456789abcdef")

    with serve_seekable_media_input(_FieldFile(storage)) as media_input:
        unauthorized_url = media_input.url.replace("/video.mp4", "x/video.mp4")
        with pytest.raises(HTTPError) as exc_info:
            urlopen(unauthorized_url, timeout=2)

    assert exc_info.value.code == 404
    assert storage.calls == []


@pytest.mark.unit
def test_seekable_head_preserves_range_policy_without_reading_bytes() -> None:
    storage = _RangeStorage(b"0123456789abcdef")
    with serve_seekable_media_input(_FieldFile(storage)) as media_input:
        request = Request(
            media_input.url, method="HEAD", headers={"Range": "bytes=4-8"}
        )
        with urlopen(request, timeout=2) as response:
            assert response.status == 206
            assert response.headers["Content-Range"] == "bytes 4-8/16"
            assert response.headers["Content-Length"] == "5"
            assert response.read() == b""

        request = Request(media_input.url, method="HEAD", headers={"Range": ""})
        with pytest.raises(HTTPError) as exc_info:
            urlopen(request, timeout=2)
        with exc_info.value as response:
            assert response.code == 416
            assert response.headers["Content-Range"] == "bytes */16"

    assert storage.calls == []


@pytest.mark.unit
def test_report_snapshot_completes_while_annotation_readers_hold_ranges(
    tmp_path: Path,
) -> None:
    readers_open = threading.Barrier(3)
    snapshot_finished = threading.Event()

    class PausedStorage(EncryptedStorage):
        def iter_decrypted_range(
            self, name: str, *, start: int, end: int, chunk_size: int = 64 * 1024
        ) -> Iterator[bytes]:
            chunks = super().iter_decrypted_range(
                name, start=start, end=end, chunk_size=chunk_size
            )
            first = next(chunks)
            readers_open.wait(timeout=10)
            if not snapshot_finished.wait(timeout=10):
                raise TimeoutError(
                    "Report snapshot did not complete during range reads"
                )
            yield first
            yield from chunks

    video_bytes = bytes(range(256)) * 1024
    storage = PausedStorage(location=tmp_path, master_key=b"k" * 32)
    storage.save("video.mp4", BytesIO(video_bytes))
    report_bytes = b"%PDF-1.4\n" * 8192
    report = tmp_path / "report.pdf"
    report.write_bytes(report_bytes)
    destination = tmp_path / "snapshot.pdf"

    def capture_report() -> str:
        readers_open.wait(timeout=10)
        try:
            return atomic_report_source_snapshot(
                source=report, destination=destination
            ).sha256
        finally:
            snapshot_finished.set()

    with serve_seekable_media_input(_FieldFile(storage)) as source:

        def read_range(start: int, end: int) -> bytes:
            enquiry = Request(source.url, headers={"Range": f"bytes={start}-{end}"})
            with urlopen(enquiry, timeout=15) as response:
                assert response.status == 206
                return response.read()

        with ThreadPoolExecutor(max_workers=3) as executor:
            first = executor.submit(read_range, 100, 100_099)
            second = executor.submit(read_range, 120_000, 220_000)
            imported = executor.submit(capture_report)
            assert imported.result(timeout=15) == sha256(report_bytes).hexdigest()
            assert first.result(timeout=15) == video_bytes[100:100_100]
            assert second.result(timeout=15) == video_bytes[120_000:220_001]
    assert destination.read_bytes() == report_bytes


@pytest.mark.unit
@pytest.mark.parametrize("decoder_fails", [False, True])
def test_seekable_media_input_propagates_storage_error_after_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    decoder_fails: bool,
) -> None:
    storage = _RangeStorage(b"0123456789abcdef")
    failure = RuntimeError("AES-GCM authentication failed")

    def fail_read(
        name: str,
        *,
        start: int,
        end: int,
        chunk_size: int,
    ) -> Iterable[bytes]:
        raise failure

    monkeypatch.setattr(storage, "iter_decrypted_range", fail_read)
    threads_before = set(threading.enumerate())
    source_url: str | None = None
    with pytest.raises(RuntimeError, match="authentication failed") as exc_info:
        with serve_seekable_media_input(_FieldFile(storage)) as source:
            source_url = source.url
            with urlopen(source.url, timeout=2) as response:
                with pytest.raises(IncompleteRead):
                    response.read()
            if decoder_fails:
                raise RuntimeError("ffmpeg decode failed")

    assert exc_info.value is failure
    assert set(threading.enumerate()) <= threads_before
    assert source_url is not None
    with pytest.raises(URLError):
        urlopen(source_url, timeout=2)


@pytest.mark.unit
def test_seekable_media_input_preserves_decoder_error_after_cleanup() -> None:
    threads_before = set(threading.enumerate())
    source_url: str | None = None
    with pytest.raises(RuntimeError, match="decoder failure"):
        with serve_seekable_media_input(_FieldFile(_RangeStorage(b"video"))) as source:
            source_url = source.url
            with urlopen(source.url, timeout=2) as response:
                assert response.read() == b"video"
            raise RuntimeError("decoder failure")

    assert set(threading.enumerate()) <= threads_before
    assert source_url is not None
    with pytest.raises(URLError):
        urlopen(source_url, timeout=2)
