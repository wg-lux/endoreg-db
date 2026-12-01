from __future__ import annotations

import io
import os
import struct
from dataclasses import dataclass
from functools import partial
from typing import BinaryIO
from collections.abc import Iterable, Iterator
from collections.abc import Buffer
from cryptography.exceptions import InvalidTag
from endoreg_db import endoreg_rust_backend as native
from endoreg_db.utils.rust_backend import (
    parse_encrypted_header_metadata,
    require_encrypted_chunk_reader,
    require_encrypted_chunk_writer,
)
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from endoreg_db.config.secret_keyring import (
    configured_master_keys,
)

MAGIC = b"LXENC01\n"
HEADER_LENGTH_STRUCT = struct.Struct(">I")
CHUNK_LENGTH_STRUCT = struct.Struct(">I")
DEFAULT_CHUNK_SIZE = 1024 * 1024
DEK_SIZE = 32
NONCE_PREFIX_SIZE = 8
WRAP_NONCE_SIZE = 12
WRAP_AAD = b"lx-annotate:dek-wrap:v1"
MAX_HEADER_SIZE = 64 * 1024
MAX_CHUNK_SIZE = 64 * 1024 * 1024
AUTHENTICATION_TAG_SIZE = 16

# Version two authenticates the final chunk (whole-chunk truncation and
# extension fail), selects the wrapping key by identifier instead of trial
# decryption, and binds the wrapped data key to an authenticated file identifier.
# Writers emit version two; version one remains readable for existing media.
FORMAT_VERSION = 2
ALGORITHM_V1 = "AESGCM-chunked-v1"
ALGORITHM_V2 = "AESGCM-chunked-v2"
WRAP_AAD_V2_PREFIX = b"lx-annotate:dek-wrap:v2"
KEY_ID_DOMAIN = b"lx-annotate:master-key-id:v2\x00"
KEY_ID_SIZE = 16
FILE_ID_SIZE = 16
_SUPPORTED_CONTRACTS = {(1, ALGORITHM_V1), (2, ALGORITHM_V2)}


def _require_encrypted_record_cursor(class_name: str) -> None:
    if not callable(getattr(native, class_name, None)):
        raise RuntimeError(
            "The LXENC record cursor requires matching Python and native backend "
            "artifacts"
        )


def _require_encrypted_key_runtime() -> None:
    if not all(
        callable(getattr(native, name, None))
        for name in (
            "encrypted_master_key_id",
            "wrap_encrypted_file_data_key",
            "unwrap_encrypted_file_data_key",
        )
    ):
        raise RuntimeError(
            "The LXENC key wrapper requires matching Python and native backend artifacts; "
            "install or rebuild them together before reading or writing media"
        )


def _header_field_bytes(value: Buffer) -> bytes:
    if isinstance(value, bytes):
        return value
    buffer = memoryview(value)
    if not buffer.c_contiguous:
        raise BufferError("memoryview: underlying buffer is not C-contiguous")
    return bytes(buffer)


def load_master_read_keys() -> tuple[bytes, ...]:
    try:
        ring = configured_master_keys()
    except ValueError as exc:
        raise RuntimeError(str(exc)) from None
    if ring is None:
        raise RuntimeError("A configured master key is required for encrypted storage")
    return ring.readers


def load_master_key() -> bytes:
    return load_master_read_keys()[0]


def decrypt_wrapped_key(nonce: bytes, ciphertext: bytes, aad: bytes) -> bytes:
    """Only explicitly enrolled retiring keys may authenticate existing material."""
    for key in load_master_read_keys():
        try:
            return AESGCM(key).decrypt(nonce, ciphertext, aad)
        except InvalidTag:
            continue
    raise InvalidTag("No configured generation authenticated the wrapped key")


def master_key_id(master_key: bytes) -> bytes:
    """Non-secret identifier of a master key: a domain-separated SHA-256 prefix."""
    _require_encrypted_key_runtime()
    return native.encrypted_master_key_id(master_key)


def select_file_master_key(header: EncryptedFileHeader) -> bytes:
    keys = load_master_read_keys()
    key = find_file_master_key(header, keys, stop_at_identifier_match=True)
    if key is None:
        raise InvalidTag("No configured generation authenticated the file")
    return key


def find_file_master_key(
    header: EncryptedFileHeader,
    keys: tuple[bytes, ...],
    *,
    stop_at_identifier_match: bool,
) -> bytes | None:
    """Authenticate against the supplied snapshot in generation order."""
    _require_encrypted_key_runtime()
    if not callable(getattr(native, "resolve_encrypted_file_master_key", None)):
        raise RuntimeError(
            "LXENC master key selection requires matching Python and native backend "
            "artifacts"
        )
    index, invalid_named_key = native.resolve_encrypted_file_master_key(
        header.to_bytes(), keys, stop_at_identifier_match
    )
    if invalid_named_key:
        raise InvalidTag
    return keys[index] if index is not None else None


@dataclass(frozen=True)
class EncryptedFileHeader:
    version: int
    algorithm: str
    chunk_size: int
    wrapped_dek: bytes
    wrap_nonce: bytes
    nonce_prefix: bytes
    key_id: bytes | None = None
    file_id: bytes | None = None

    def __post_init__(self) -> None:
        if (
            type(self.version) is not int
            or (self.version, self.algorithm) not in _SUPPORTED_CONTRACTS
        ):
            raise ValueError("Unsupported encrypted file header version or algorithm")
        if self.version == 2:
            if (
                self.key_id is None
                or self.file_id is None
                or len(self.key_id) != KEY_ID_SIZE
                or len(self.file_id) != FILE_ID_SIZE
            ):
                raise ValueError("Encrypted file header identifiers are malformed")
        elif self.key_id is not None or self.file_id is not None:
            raise ValueError("Version one encrypted headers carry no identifiers")
        if (
            type(self.chunk_size) is not int
            or not 0 < self.chunk_size <= MAX_CHUNK_SIZE
        ):
            raise ValueError(
                "Encrypted chunk size exceeds the bounded streaming contract"
            )
        if (
            len(self.wrapped_dek) != DEK_SIZE + 16
            or len(self.wrap_nonce) != WRAP_NONCE_SIZE
            or len(self.nonce_prefix) != NONCE_PREFIX_SIZE
        ):
            raise ValueError("Malformed encrypted file key material")

    @property
    def authenticates_end(self) -> bool:
        """Version two requires an authenticated terminal chunk."""
        return self.version == 2

    def to_bytes(self) -> bytes:
        return native.serialize_encrypted_header(
            self.version,
            self.chunk_size,
            (
                _header_field_bytes(self.wrapped_dek),
                _header_field_bytes(self.wrap_nonce),
                _header_field_bytes(self.nonce_prefix),
            ),
            (
                _header_field_bytes(self.key_id) if self.key_id is not None else None,
                _header_field_bytes(self.file_id) if self.file_id is not None else None,
            ),
        )

    @classmethod
    def from_bytes(cls, data: bytes) -> "EncryptedFileHeader":
        (
            version,
            algorithm,
            chunk_size,
            wrapped_dek,
            wrap_nonce,
            nonce_prefix,
            key_id,
            file_id,
        ) = parse_encrypted_header_metadata(data)
        return cls(
            version,
            algorithm,
            chunk_size,
            wrapped_dek,
            wrap_nonce,
            nonce_prefix,
            key_id,
            file_id,
        )


@dataclass(frozen=True)
class EncryptedChunkIndexEntry:
    counter: int
    ciphertext_offset: int
    ciphertext_length: int
    plaintext_offset: int
    plaintext_length: int


@dataclass(frozen=True)
class EncryptedFileLayout:
    """Constant-time description of the chunked encrypted file layout."""

    header: EncryptedFileHeader
    header_bytes: bytes
    data_offset: int
    plaintext_size: int
    chunk_count: int


def build_file_header(
    *, master_key: bytes, chunk_size: int = DEFAULT_CHUNK_SIZE
) -> EncryptedFileHeader:
    """Create a version-two header with a fresh data key and file identifier."""
    require_encrypted_chunk_writer()
    _require_encrypted_record_cursor("EncryptedChunkWriteCursor")
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")
    key_id = master_key_id(master_key)
    file_id = os.urandom(FILE_ID_SIZE)
    dek = os.urandom(DEK_SIZE)
    wrap_nonce = os.urandom(WRAP_NONCE_SIZE)
    wrapped_dek = native.wrap_encrypted_file_data_key(
        master_key, dek, wrap_nonce, file_id
    )
    return EncryptedFileHeader(
        version=FORMAT_VERSION,
        algorithm=ALGORITHM_V2,
        chunk_size=chunk_size,
        wrapped_dek=wrapped_dek,
        wrap_nonce=wrap_nonce,
        nonce_prefix=os.urandom(NONCE_PREFIX_SIZE),
        key_id=key_id,
        file_id=file_id,
    )


def unwrap_file_dek(header: EncryptedFileHeader, master_key: bytes) -> bytes:
    _require_encrypted_key_runtime()
    dek = native.unwrap_encrypted_file_data_key(header.to_bytes(), master_key)
    if dek is not None:
        return dek
    if header.key_id is not None and master_key_id(master_key) != header.key_id:
        raise InvalidTag("The master key does not match the file's key identifier")
    raise InvalidTag


def encrypt_chunks(
    header: EncryptedFileHeader,
    header_bytes: bytes,
    dek: bytes,
    chunks: Iterable[bytes],
) -> Iterator[bytes]:
    """Yield length-prefixed chunk records for plaintext split at chunk_size.

    Only the last chunk may be shorter. One chunk of look-ahead marks the final
    chunk; a version-two empty input produces one empty terminal chunk.
    """
    write_record = require_encrypted_chunk_writer()
    _require_encrypted_record_cursor("EncryptedChunkWriteCursor")
    if len(dek) not in {16, 24, 32}:
        raise ValueError("AESGCM key must be 128, 192, or 256 bits.")
    cursor = native.EncryptedChunkWriteCursor(chunks, header.authenticates_end)
    while (record := cursor.next_record()) is not None:
        plaintext, counter, final = record
        yield write_record(header_bytes, dek, plaintext, counter, final)


def write_header(stream: BinaryIO, header: EncryptedFileHeader) -> bytes:
    encoded = header.to_bytes()
    stream.write(MAGIC)
    stream.write(HEADER_LENGTH_STRUCT.pack(len(encoded)))
    stream.write(encoded)
    return encoded


def _read_up_to(source: BinaryIO, size: int) -> bytes:
    """Fill bounded records even when a stream returns short reads."""
    if size <= 0:
        return b""
    first = source.read(size)
    if not first or len(first) == size:
        return first
    parts = bytearray(first)
    while len(parts) < size:
        chunk = source.read(size - len(parts))
        if not chunk:
            break
        parts.extend(chunk)
    return bytes(parts)


def read_header(stream: BinaryIO) -> tuple[EncryptedFileHeader, bytes]:
    magic = _read_up_to(stream, len(MAGIC))
    if magic != MAGIC:
        raise ValueError("Unsupported encrypted file format")
    header_length_bytes = _read_up_to(stream, HEADER_LENGTH_STRUCT.size)
    header_length = native.encrypted_header_byte_length(header_length_bytes)
    encoded = _read_up_to(stream, header_length)
    if len(encoded) != header_length:
        raise ValueError("Encrypted file header is truncated")
    return EncryptedFileHeader.from_bytes(encoded), encoded


def _iter_plaintext_chunks(source: BinaryIO, chunk_size: int) -> Iterator[bytes]:
    while True:
        chunk = _read_up_to(source, chunk_size)
        if not chunk:
            return
        yield chunk
        if len(chunk) < chunk_size:
            return


def encrypt_stream(
    source: BinaryIO,
    destination: BinaryIO,
    *,
    master_key: bytes,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> EncryptedFileHeader:
    header = build_file_header(master_key=master_key, chunk_size=chunk_size)
    header_bytes = write_header(destination, header)
    dek = unwrap_file_dek(header, master_key)
    for record in encrypt_chunks(
        header, header_bytes, dek, _iter_plaintext_chunks(source, chunk_size)
    ):
        destination.write(record)
    return header


def _read_chunk_length(source: BinaryIO) -> int | None:
    length_bytes = _read_up_to(source, CHUNK_LENGTH_STRUCT.size)
    if not length_bytes:
        return None
    if len(length_bytes) != CHUNK_LENGTH_STRUCT.size:
        raise ValueError("Encrypted chunk length is truncated")
    (length,) = CHUNK_LENGTH_STRUCT.unpack(length_bytes)
    return length


def _authenticate_chunk(
    header_bytes: bytes, dek: bytes, ciphertext: bytes, counter: int, final: bool
) -> bytes:
    decrypt = require_encrypted_chunk_reader()
    plaintext = decrypt(header_bytes, dek, ciphertext, counter, final)
    if plaintext is None:
        raise InvalidTag
    return plaintext


def iter_decrypted_chunks(
    source: BinaryIO,
    *,
    master_key: bytes,
) -> Iterator[bytes]:
    require_encrypted_chunk_reader()
    _require_encrypted_record_cursor("EncryptedChunkReadCursor")
    header, header_bytes = read_header(source)
    dek = unwrap_file_dek(header, master_key)
    cursor = native.EncryptedChunkReadCursor(
        header.chunk_size, header.authenticates_end
    )
    read_up_to = partial(_read_up_to, source)
    while (record := cursor.next_record(read_up_to)) is not None:
        ciphertext, counter, final = record
        yield _authenticate_chunk(header_bytes, dek, ciphertext, counter, final)


def _seek_chunk_record(
    source: BinaryIO, layout: EncryptedFileLayout, counter: int
) -> tuple[int, int, int]:
    """Validate the length field and leave the stream at the ciphertext."""
    record_offset, plaintext_offset, plaintext_length = (
        native.encrypted_record_geometry(
            layout.header.chunk_size, layout.plaintext_size, layout.data_offset, counter
        )
    )
    source.seek(record_offset)
    ciphertext_length = _read_chunk_length(source)
    if ciphertext_length is None:
        raise ValueError("Encrypted chunk length is truncated")
    if ciphertext_length != plaintext_length + AUTHENTICATION_TAG_SIZE:
        raise ValueError("Encrypted chunk length does not match chunk geometry")
    return ciphertext_length, plaintext_offset, plaintext_length


def build_chunk_index(
    source: BinaryIO,
) -> tuple[EncryptedFileHeader, bytes, list[EncryptedChunkIndexEntry], int]:
    layout = inspect_encrypted_file_layout(source)
    header = layout.header
    index: list[EncryptedChunkIndexEntry] = []
    for counter in range(layout.chunk_count):
        ciphertext_length, plaintext_offset, plaintext_length = _seek_chunk_record(
            source, layout, counter
        )
        index.append(
            EncryptedChunkIndexEntry(
                counter,
                source.tell(),
                ciphertext_length,
                plaintext_offset,
                plaintext_length,
            )
        )
    return header, layout.header_bytes, index, layout.plaintext_size


def inspect_encrypted_file_layout(source: BinaryIO) -> EncryptedFileLayout:
    """Inspect size and chunk geometry without walking every encrypted chunk."""
    header, header_bytes = read_header(source)
    data_offset = source.tell()
    source.seek(0, io.SEEK_END)
    encrypted_size = source.tell()
    if encrypted_size < data_offset:
        raise ValueError("Encrypted file payload size is invalid")
    plaintext_size, chunk_count, partial_final = native.encrypted_payload_geometry(
        header_bytes, data_offset, encrypted_size
    )
    if partial_final is not None:
        final_record_offset, expected_length = partial_final
        source.seek(final_record_offset)
        length = _read_up_to(source, CHUNK_LENGTH_STRUCT.size)
        if len(length) != CHUNK_LENGTH_STRUCT.size:
            raise ValueError("Encrypted final chunk length is truncated")
        (ciphertext_length,) = CHUNK_LENGTH_STRUCT.unpack(length)
        native.validate_encrypted_partial_record(
            header_bytes, chunk_count - 1, ciphertext_length, expected_length
        )

    return EncryptedFileLayout(
        header=header,
        header_bytes=header_bytes,
        data_offset=data_offset,
        plaintext_size=plaintext_size,
        chunk_count=chunk_count,
    )


def _decrypt_record(
    source: BinaryIO,
    layout: EncryptedFileLayout,
    dek: bytes,
    counter: int,
) -> tuple[int, bytes]:
    ciphertext_length, plaintext_offset, _ = _seek_chunk_record(source, layout, counter)
    ciphertext = _read_up_to(source, ciphertext_length)
    if len(ciphertext) != ciphertext_length:
        raise ValueError("Encrypted chunk payload is truncated")
    final = counter == layout.chunk_count - 1
    plaintext = _authenticate_chunk(
        layout.header_bytes, dek, ciphertext, counter, final
    )
    return plaintext_offset, plaintext


def authenticate_terminal_chunk(
    source: BinaryIO,
    *,
    master_key: bytes,
    layout: EncryptedFileLayout,
) -> None:
    """Authenticate the final chunk so the reported size cannot hide truncation.

    Version one has no authenticated end; callers need an independent reference.
    """
    if not layout.header.authenticates_end:
        return
    dek = unwrap_file_dek(layout.header, master_key)
    _decrypt_record(source, layout, dek, layout.chunk_count - 1)


def iter_decrypted_byte_range(
    source: BinaryIO,
    *,
    master_key: bytes,
    start: int,
    end: int,
    output_chunk_size: int = 64 * 1024,
    layout: EncryptedFileLayout | None = None,
) -> Iterator[bytes]:
    if start < 0 or end < start:
        raise ValueError(f"Invalid byte range: {start}-{end}")

    require_encrypted_chunk_reader()
    if output_chunk_size <= 0:
        raise ValueError("output_chunk_size must be positive")

    file_layout = layout or inspect_encrypted_file_layout(source)
    if end >= file_layout.plaintext_size:
        raise ValueError(
            f"Requested byte range {start}-{end} exceeds plaintext size "
            f"{file_layout.plaintext_size}"
        )

    header = file_layout.header
    dek = unwrap_file_dek(header, master_key)
    first_counter = start // header.chunk_size
    last_counter = end // header.chunk_size
    terminal_counter = file_layout.chunk_count - 1
    if header.authenticates_end and first_counter != terminal_counter:
        # Even an early range must reject a removed or altered terminal record.
        _decrypt_record(source, file_layout, dek, terminal_counter)

    for counter in range(first_counter, last_counter + 1):
        plaintext_offset, plaintext = _decrypt_record(source, file_layout, dek, counter)
        slice_start = max(start - plaintext_offset, 0)
        slice_end = min(end - plaintext_offset + 1, len(plaintext))
        for offset in range(slice_start, slice_end, output_chunk_size):
            yield plaintext[offset : min(slice_end, offset + output_chunk_size)]
        del plaintext  # Release this record before allocating the next one.


class DecryptedStream(io.RawIOBase):
    def __init__(self, source: BinaryIO, *, master_key: bytes):
        self._source = source
        self._chunks = iter_decrypted_chunks(source, master_key=master_key)
        self._buffer = bytearray()
        self._closed = False

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._source.close()
        super().close()

    def readinto(self, b: Buffer) -> int | None:
        if self._closed:
            return 0
        target = memoryview(b)
        while len(self._buffer) < len(target):
            try:
                self._buffer.extend(next(self._chunks))
            except StopIteration:
                break
        if not self._buffer:
            return 0
        size = min(len(target), len(self._buffer))
        target[:size] = self._buffer[:size]
        del self._buffer[:size]
        return size
