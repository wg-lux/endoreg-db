from __future__ import annotations

import io
import os
import tempfile
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from pathlib import Path
from typing import BinaryIO, Protocol, TypeAlias, cast

from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import File
from django.core.files.storage import FileSystemStorage, Storage
from django.core.files.utils import validate_file_name
from django.utils.deconstruct import deconstructible
from django.views.decorators.debug import sensitive_variables

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.helpers.typing import DjangoFile
from endoreg_db.utils.encryption.rotation import storage_write_lock
from endoreg_db.utils.file_inventory import observe_file_operation
from endoreg_db.utils.file_operations import (
    atomic_move_file,
    ensure_directory,
    safe_unlink_file,
)
from endoreg_db.utils.rust_backend import is_lx_encrypted_file

from .encryption import (
    DEFAULT_CHUNK_SIZE,
    DecryptedStream,
    EncryptedFileHeader,
    EncryptedFileLayout,
    authenticate_terminal_chunk,
    encrypt_stream,
    inspect_encrypted_file_layout,
    iter_decrypted_byte_range,
    load_master_key,
    load_master_read_keys,
    read_header,
    select_file_master_key,
    unwrap_file_dek,
)
from .encryption import MAGIC as MAGIC

IndexCacheKey: TypeAlias = tuple[str, int, int, int, int, int]
IndexCacheValue: TypeAlias = EncryptedFileLayout


class _HasFileLike(Protocol):
    file: BinaryIO


class _EncryptedStorageLike(Protocol):
    def open(self, name: str, mode: str = "rb") -> DjangoFile: ...


class _FileSystemStorageInit(Protocol):
    def __call__(
        self,
        storage: FileSystemStorage,
        *,
        location: str | Path | None = None,
        base_url: str | None = None,
        file_permissions_mode: int | None = None,
        directory_permissions_mode: int | None = None,
        allow_overwrite: bool = False,
    ) -> None: ...


class EncryptedStorage(FileSystemStorage):
    """
    File-system-backed storage that persists only ciphertext on disk.
    """

    def __init__(
        self,
        location: str | Path | None = None,
        base_url: str | None = None,
        file_permissions_mode: int | None = None,
        directory_permissions_mode: int | None = None,
        allow_overwrite: bool = False,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        master_key: bytes | None = None,
    ):
        filesystem_storage_init = cast(
            _FileSystemStorageInit,
            getattr(FileSystemStorage, "__init__"),
        )
        filesystem_storage_init(
            self,
            location=location,
            base_url=base_url,
            file_permissions_mode=file_permissions_mode,
            directory_permissions_mode=directory_permissions_mode,
            allow_overwrite=allow_overwrite,
        )
        self.chunk_size = chunk_size
        self._explicit_master_key = master_key
        self._master_key = self._resolve_master_key(master_key)
        self._index_cache: dict[IndexCacheKey, IndexCacheValue] = {}

    @staticmethod
    def _resolve_master_key(master_key: bytes | None) -> bytes:
        if master_key is None:
            try:
                return load_master_key()
            except RuntimeError as exc:
                raise ImproperlyConfigured(str(exc)) from exc

        if len(master_key) not in {16, 24, 32}:
            raise ValueError("master_key must be 16, 24, or 32 bytes for AES-GCM.")
        return master_key

    def _open(self, name: str, mode: str = "rb") -> DjangoFile:
        if any(flag in mode for flag in ("w", "a", "+")):
            raise ValueError("EncryptedStorage only supports read-only open()")
        full_path = Path(self.path(name))
        stream = open(full_path, "rb")
        try:
            key = self._explicit_master_key
            if key is None:
                header, _ = read_header(stream)
                key = select_file_master_key(header)
                stream.seek(0)
            decrypted = DecryptedStream(stream, master_key=key)
        except BaseException:
            stream.close()
            raise
        buffered = io.BufferedReader(decrypted)
        return File(cast(BinaryIO, buffered), name)

    def open(self, name: str, mode: str = "rb") -> DjangoFile:
        return self._open(name, mode)

    def delete(self, name: str) -> None:
        if not name:
            raise ValueError("An encrypted artifact name is required")
        path = Path(self.path(name))
        with storage_write_lock(path):
            safe_unlink_file(path, missing_ok=True)

    def open_encrypted(self, name: str) -> BinaryIO:
        full_path = Path(self.path(name))
        return open(full_path, "rb")

    def is_encrypted(self, name: str) -> bool:
        full_path = Path(self.path(name))
        return is_lx_encrypted_file(full_path)

    def _get_cached_index(self, name: str) -> IndexCacheValue:
        full_path = Path(self.path(name))
        stat = full_path.stat()
        cache_key = (
            str(full_path),
            stat.st_dev,
            stat.st_ino,
            stat.st_ctime_ns,
            stat.st_mtime_ns,
            stat.st_size,
        )
        cached = self._index_cache.get(cache_key)
        if cached is not None:
            return cached

        with self.open_encrypted(name) as source:
            index_payload = inspect_encrypted_file_layout(source)
            # Version two: authenticate the end once per file identity so a
            # reported size or a served range cannot hide removed chunks.
            authenticate_terminal_chunk(
                source,
                master_key=self._layout_key(index_payload.header),
                layout=index_payload,
            )
        self._index_cache.clear()
        self._index_cache[cache_key] = index_payload
        return index_payload

    def _layout_key(self, header: EncryptedFileHeader) -> bytes:
        if self._explicit_master_key is None:
            return select_file_master_key(header)
        unwrap_file_dek(header, self._explicit_master_key)
        return self._explicit_master_key

    def get_plaintext_size(self, name: str) -> int:
        layout = self._get_cached_index(name)
        if self._explicit_master_key is None:
            select_file_master_key(layout.header)
        else:
            unwrap_file_dek(layout.header, self._explicit_master_key)
        return layout.plaintext_size

    @sensitive_variables()
    def plaintext_sha256(self, name: str, *, chunk_size: int) -> str:
        """Hash one authenticated file generation through the storage boundary."""
        keys = (
            load_master_read_keys()
            if self._explicit_master_key is None
            else (self._explicit_master_key,)
        )
        return native.stable_file_identity(
            Path(self.path(name)), chunk_size, list(keys), require_encrypted=True
        )[2]

    def iter_decrypted_range(
        self,
        name: str,
        *,
        start: int,
        end: int,
        chunk_size: int = 64 * 1024,
    ) -> Iterator[bytes]:
        # Keep authentication and every yielded chunk on one file generation,
        # including when a writer atomically replaces its pathname.
        with self.open_encrypted(name) as source:
            layout = inspect_encrypted_file_layout(source)
            key = self._layout_key(layout.header)
            yield from iter_decrypted_byte_range(
                source,
                master_key=key,
                start=start,
                end=end,
                output_chunk_size=chunk_size,
                layout=layout,
            )

    def _save(self, name: str, content: object) -> str:
        with storage_write_lock(Path(self.path(name))):
            return self._save_locked(name, content)

    def save_with_intent(
        self,
        name: str,
        content: object,
        *,
        before_write: Callable[[str], None],
        max_length: int | None = None,
    ) -> str:
        """Record caller-owned durable intent for the exact name before writing.

        The callback must commit its existing ownership record before returning.
        It must not recursively save/delete this name. Callback failure creates
        no artifact; a later failure leaves the recorded intent for recovery.
        """
        validate_file_name(name, allow_relative_path=True)
        with storage_write_lock(Path(self.path(name))):
            return self._save_locked(
                name, content, before_write=before_write, max_length=max_length
            )

    def _save_locked(
        self,
        name: str,
        content: object,
        *,
        before_write: Callable[[str], None] | None = None,
        max_length: int | None = None,
    ) -> str:
        clean_name = self.get_available_name(name, max_length=max_length)
        validate_file_name(clean_name, allow_relative_path=True)
        full_path = Path(self.path(clean_name))
        # The requested-name lock serializes name selection. A collision suffix
        # is also locked so a caller targeting that exact name cannot race us.
        with (
            nullcontext()
            if full_path == Path(self.path(name))
            else storage_write_lock(full_path)
        ):
            if before_write is not None:
                if full_path.exists():
                    raise FileExistsError("Publication intent requires a new artifact")
                before_write(clean_name)
            return self._write_encrypted_file(clean_name, content)

    def _write_encrypted_file(self, clean_name: str, content: object) -> str:
        full_path = Path(self.path(clean_name))
        ensure_directory(full_path.parent)

        fd, tmp_path_str = tempfile.mkstemp(
            prefix=f".{full_path.name}.",
            suffix=".tmp",
            dir=str(full_path.parent),
        )
        tmp_path = Path(tmp_path_str)
        try:
            source = (
                cast(_HasFileLike, content).file
                if hasattr(content, "file")
                else cast(BinaryIO, content)
            )
            with os.fdopen(fd, "wb") as tmp_handle:
                observe_file_operation("temporary", "planned", destination=tmp_path)
                encrypt_stream(
                    source,
                    tmp_handle,
                    master_key=self._explicit_master_key or load_master_key(),
                    chunk_size=self.chunk_size,
                )
                tmp_handle.flush()
                os.fsync(tmp_handle.fileno())

            atomic_move_file(source=tmp_path, destination=full_path)
        except Exception:
            safe_unlink_file(tmp_path, missing_ok=True)
            raise

        return str(Path(clean_name).as_posix())

    def repair_plaintext_file(self, name: str) -> bool:
        with storage_write_lock(Path(self.path(name))):
            return self._repair_plaintext_file_locked(name)

    def _repair_plaintext_file_locked(self, name: str) -> bool:
        """
        Re-encrypt a raw plaintext file in managed storage in place.

        Returns True when a plaintext file was rewritten, False when the file
        already appeared to be encrypted.
        """

        if self.is_encrypted(name):
            return False

        full_path = Path(self.path(name))
        original_stat = full_path.stat()
        fd, tmp_path_str = tempfile.mkstemp(
            prefix=f".{full_path.name}.",
            suffix=".tmp",
            dir=str(full_path.parent),
        )
        tmp_path = Path(tmp_path_str)

        try:
            with open(full_path, "rb") as source, os.fdopen(fd, "wb") as destination:
                observe_file_operation("temporary", "planned", destination=tmp_path)
                encrypt_stream(
                    source,
                    destination,
                    master_key=self._explicit_master_key or load_master_key(),
                    chunk_size=self.chunk_size,
                )
                destination.flush()
                os.fsync(destination.fileno())

            os.chmod(tmp_path, original_stat.st_mode)
            atomic_move_file(source=tmp_path, destination=full_path)
            self._index_cache.clear()
        except Exception:
            safe_unlink_file(tmp_path, missing_ok=True)
            raise

        return True


@deconstructible
class LazyEncryptedStorage(Storage):
    """
    Lazily construct EncryptedStorage so model import does not require the key.

    The master key is still required before any read/write operation. This lets
    migrations and tests import models without materializing storage until a
    protected payload is actually accessed.
    """

    def __init__(
        self,
        *,
        location: str | Path | None = None,
        base_url: str | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ):
        self.location = str(location) if location is not None else None
        self.base_url = base_url
        self.chunk_size = chunk_size
        self._wrapped: EncryptedStorage | None = None

    @property
    def wrapped(self) -> EncryptedStorage:
        if self._wrapped is None:
            self._wrapped = EncryptedStorage(
                location=self.location,
                base_url=self.base_url,
                chunk_size=self.chunk_size,
            )
        return self._wrapped

    def _open(self, name: str, mode: str = "rb") -> DjangoFile:
        return cast(_EncryptedStorageLike, self.wrapped).open(name, mode)

    def _save(self, name: str, content: object) -> str:
        return self.wrapped.save(name, cast(BinaryIO, content))

    def save_with_intent(
        self,
        name: str,
        content: object,
        *,
        before_write: Callable[[str], None],
        max_length: int | None = None,
    ) -> str:
        return self.wrapped.save_with_intent(
            name, content, before_write=before_write, max_length=max_length
        )

    def delete(self, name: str) -> None:
        self.wrapped.delete(name)

    def exists(self, name: str) -> bool:
        return self.wrapped.exists(name)

    def path(self, name: str) -> str:
        return self.wrapped.path(name)

    def size(self, name: str) -> int:
        return self.wrapped.size(name)

    def url(self, name: str | None) -> str:
        if name is None:
            raise ValueError("name must not be None")
        return self.wrapped.url(name)

    def get_available_name(self, name: str, max_length: int | None = None) -> str:
        return self.wrapped.get_available_name(name, max_length=max_length)

    def open_encrypted(self, name: str):
        return self.wrapped.open_encrypted(name)

    def is_encrypted(self, name: str) -> bool:
        return self.wrapped.is_encrypted(name)

    def get_plaintext_size(self, name: str) -> int:
        return self.wrapped.get_plaintext_size(name)

    def plaintext_sha256(self, name: str, *, chunk_size: int) -> str:
        return self.wrapped.plaintext_sha256(name, chunk_size=chunk_size)

    def iter_decrypted_range(
        self,
        name: str,
        *,
        start: int,
        end: int,
        chunk_size: int = 64 * 1024,
    ) -> Iterator[bytes]:
        yield from self.wrapped.iter_decrypted_range(
            name,
            start=start,
            end=end,
            chunk_size=chunk_size,
        )

    def repair_plaintext_file(self, name: str) -> bool:
        return self.wrapped.repair_plaintext_file(name)
