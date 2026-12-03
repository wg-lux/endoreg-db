from __future__ import annotations

import asyncio
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Callable,
    Generator,
    Iterable,
    Iterator,
)
from io import BufferedIOBase
from pathlib import Path
from typing import NamedTuple, Protocol, TypeGuard, cast

from asgiref.sync import sync_to_async
from django.http import HttpResponse, StreamingHttpResponse
from django.utils.http import content_disposition_header

from lx_dtypes.models.contracts.media_streaming import (
    ByteRange,
    MediaStreamDisposition,
)
from endoreg_db import endoreg_rust_backend as native
from endoreg_db.utils.paths import (
    ensure_within_storage_root,
    resolve_existing_protected_media_path,
)
from endoreg_db.utils.rust_backend import is_lx_encrypted_file


async def _stream_operation[T](operation: Callable[[], T]) -> T:
    # A cancelled await cannot interrupt a blocking read. Drain that one read
    # before closing its generator, including repeated disconnect cancellation.
    task = asyncio.create_task(sync_to_async(operation, thread_sensitive=True)())
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class BoundedStreamingHttpResponse(StreamingHttpResponse):
    """Keep synchronous protected readers incremental under ASGI and WSGI."""

    _iterator: Iterator[bytes] | AsyncIterator[bytes]

    async def __aiter__(self) -> AsyncGenerator[bytes, None]:
        if self.is_async:
            async for chunk in super().__aiter__():
                yield chunk
            return
        content = iter(cast(Iterable[bytes], self.streaming_content))
        # Django's public streaming_content wraps the reader in a map. Close
        # the owned reader, including middleware wrappers, rather than that map.
        close = getattr(self._iterator, "close", None)
        try:
            while True:
                chunk = await _stream_operation(lambda: next(content, None))
                if chunk is None:
                    break
                yield chunk
        finally:
            if callable(close):
                await _stream_operation(cast(Callable[[], None], close))


class _PlaintextSizeStorage(Protocol):
    def get_plaintext_size(self, name: str) -> int: ...


class _DecryptedRangeStorage(Protocol):
    def iter_decrypted_range(
        self,
        name: str,
        *,
        start: int,
        end: int,
        chunk_size: int,
    ) -> Iterable[bytes]: ...


class _ReadableFieldFile(Protocol):
    name: str
    file: BufferedIOBase

    def open(self, mode: str = "rb") -> None: ...

    def close(self) -> None: ...

    def chunks(self, chunk_size: int = 64 * 1024) -> Iterable[bytes]: ...


def _has_plaintext_size_storage(
    storage: object | None,
) -> TypeGuard[_PlaintextSizeStorage]:
    return callable(getattr(storage, "get_plaintext_size", None))


def _has_decrypted_range_storage(
    storage: object | None,
) -> TypeGuard[_DecryptedRangeStorage]:
    return callable(getattr(storage, "iter_decrypted_range", None))


def _field_file_storage(field_file: object) -> object | None:
    return getattr(field_file, "storage", None)


def _field_file_name(field_file: object) -> str:
    name = getattr(field_file, "name", None)
    if not isinstance(name, str) or not name:
        raise ValueError("field_file.name must be a non-empty string")
    return name


def _optional_field_file_name(field_file: object) -> str | None:
    name = getattr(field_file, "name", None)
    return name if isinstance(name, str) and name else None


def parse_byte_range(range_header: str, file_size: int) -> ByteRange:
    start, end = native.parse_http_byte_range(range_header, file_size)
    return ByteRange(start=start, end=end)


class MediaByteResponse(NamedTuple):
    status: int
    start: int
    end: int
    length: int
    content_range: str | None


def plan_media_byte_response(
    file_size: int, range_header: str | None
) -> MediaByteResponse:
    return MediaByteResponse(*native.plan_http_byte_response(range_header, file_size))


def field_file_size(field_file: object) -> int:
    storage = _field_file_storage(field_file)
    if _has_plaintext_size_storage(storage):
        return int(storage.get_plaintext_size(_field_file_name(field_file)))
    return int(getattr(field_file, "size"))


def _iter_seekable_bytes(
    handle: BufferedIOBase, *, start: int, end: int, chunk_size: int
) -> Iterator[bytes]:
    handle.seek(start)
    cursor = native.ByteStreamReadCursor(start, end)
    while (read_size := cursor.next_read_size(chunk_size)) is not None:
        chunk = handle.read(read_size)
        if not chunk:
            break
        yield chunk
        cursor.record_read(len(chunk))


def iter_field_file_bytes(
    field_file: object,
    *,
    start: int,
    end: int,
    chunk_size: int = 64 * 1024,
) -> Generator[bytes, None, None]:
    storage = _field_file_storage(field_file)
    if _has_decrypted_range_storage(storage):
        yield from storage.iter_decrypted_range(
            _field_file_name(field_file),
            start=start,
            end=end,
            chunk_size=chunk_size,
        )
        return

    readable_field_file = cast(_ReadableFieldFile, field_file)
    readable_field_file.open("rb")
    try:
        handle = readable_field_file.file
        if handle.seekable():
            yield from _iter_seekable_bytes(
                handle, start=start, end=end, chunk_size=chunk_size
            )
            return

        cursor = native.ByteStreamReadCursor(start, end)
        for chunk in readable_field_file.chunks(chunk_size=chunk_size):
            selection = cursor.select_chunk(len(chunk))
            if selection is None:
                continue
            local_start, local_end, finished = selection
            selected = chunk[local_start:local_end]
            if selected:
                yield selected
            if finished:
                break
    finally:
        readable_field_file.close()


def iter_file_path_bytes(
    file_path: Path,
    *,
    start: int,
    end: int,
    chunk_size: int = 64 * 1024,
) -> Iterator[bytes]:
    with open(file_path, "rb") as handle:
        yield from _iter_seekable_bytes(
            handle, start=start, end=end, chunk_size=chunk_size
        )


def _path_starts_with_encryption_magic(path: Path) -> bool:
    return is_lx_encrypted_file(path)


def field_file_has_decrypting_storage(field_file: object) -> bool:
    storage = _field_file_storage(field_file)
    return _has_decrypted_range_storage(storage) or _has_plaintext_size_storage(storage)


def field_file_has_decrypted_range_storage(field_file: object) -> bool:
    """Return whether the storage can decrypt arbitrary plaintext byte ranges."""
    return _has_decrypted_range_storage(_field_file_storage(field_file))


def field_file_is_local_encrypted_without_reader(field_file: object) -> bool:
    if field_file_has_decrypting_storage(field_file):
        return False

    candidate: Path | None = None
    try:
        candidate = Path(cast(str | Path, getattr(field_file, "path"))).resolve()
    except (AttributeError, NotImplementedError, OSError, ValueError):
        file_name = _optional_field_file_name(field_file)
        if file_name:
            candidate = resolve_existing_protected_media_path(file_name)

    if candidate is None or not candidate.exists():
        return False
    try:
        ensure_within_storage_root(candidate)
    except ValueError:
        return False
    return _path_starts_with_encryption_magic(candidate)


def local_plaintext_path_from_name(
    file_name: str | None,
    *,
    resolver: Callable[[str], Path | None] = resolve_existing_protected_media_path,
    require_protected_root: bool = True,
) -> Path | None:
    if not file_name:
        return None
    candidate = resolver(file_name)
    if candidate is None:
        return None
    if require_protected_root:
        try:
            ensure_within_storage_root(candidate)
        except ValueError:
            return None
    if _path_starts_with_encryption_magic(candidate):
        return None
    return candidate


def maybe_local_plaintext_path(field_file: object) -> Path | None:
    if field_file_has_decrypting_storage(field_file):
        return None

    try:
        path = Path(cast(str | Path, getattr(field_file, "path"))).resolve()
        if path.exists():
            try:
                ensure_within_storage_root(path)
            except ValueError:
                return None
            if _path_starts_with_encryption_magic(path):
                return None
            return path
    except (AttributeError, NotImplementedError, OSError, ValueError):
        pass

    file_name = _optional_field_file_name(field_file)
    return local_plaintext_path_from_name(file_name)


def build_partial_content_response(
    *,
    field_file: object,
    content_type: str,
    file_size: int,
    range_header: str | None,
    disposition: MediaStreamDisposition,
    filename: str,
) -> StreamingHttpResponse:
    plan = plan_media_byte_response(file_size, range_header or None)
    return build_planned_content_response(
        iter_field_file_bytes(field_file, start=plan.start, end=plan.end),
        plan,
        content_type=content_type,
        disposition=disposition,
        filename=filename,
    )


def build_partial_content_response_from_path(
    *,
    file_path: Path,
    content_type: str,
    file_size: int,
    range_header: str | None,
    disposition: MediaStreamDisposition,
    filename: str,
) -> StreamingHttpResponse:
    plan = plan_media_byte_response(file_size, range_header or None)
    return build_planned_content_response(
        iter_file_path_bytes(file_path, start=plan.start, end=plan.end),
        plan,
        content_type=content_type,
        disposition=disposition,
        filename=filename,
    )


def build_planned_content_response(
    chunks: Iterable[bytes],
    plan: MediaByteResponse,
    *,
    content_type: str,
    disposition: MediaStreamDisposition,
    filename: str,
) -> StreamingHttpResponse:
    response = BoundedStreamingHttpResponse(
        chunks, status=plan.status, content_type=content_type
    )
    if plan.content_range is not None:
        response["Content-Range"] = plan.content_range
    response["Content-Length"] = str(plan.length)
    response["Accept-Ranges"] = "bytes"
    response["Content-Disposition"] = (
        content_disposition_header(disposition == "attachment", filename) or disposition
    )
    return response


def add_cors_headers[_ResponseT: HttpResponse | StreamingHttpResponse](
    response: _ResponseT, frontend_origin: str
) -> _ResponseT:
    response["Access-Control-Allow-Origin"] = frontend_origin
    response["Access-Control-Allow-Credentials"] = "true"
    return response
