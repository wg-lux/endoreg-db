from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest

from endoreg_db.utils.encryption.encrypted import EncryptedStorage, LazyEncryptedStorage
from endoreg_db.utils.encryption.encryption import (
    build_chunk_index,
    encrypt_stream,
    inspect_encrypted_file_layout,
    iter_decrypted_byte_range,
    read_header,
)
from tests.helpers.legacy_encryption import legacy_v1_encrypted


@pytest.mark.unit
@pytest.mark.parametrize("lazy", [False, True])
def test_save_intent_records_final_collision_name_before_artifact_bytes(
    tmp_path: Path, lazy: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "endoreg_db.utils.encryption.encrypted.load_master_key", lambda: b"k" * 32
    )
    encrypted = EncryptedStorage(location=tmp_path, master_key=b"k" * 32)
    storage: EncryptedStorage | LazyEncryptedStorage = encrypted
    if lazy:
        storage = LazyEncryptedStorage(location=tmp_path)
    original = encrypted.save("candidate.bin", BytesIO(b"original"))
    recorded: list[str] = []

    def record_intent(name: str) -> None:
        assert name != original
        assert not storage.exists(name)
        assert not list(tmp_path.glob("*.tmp"))
        recorded.append(name)

    saved = storage.save_with_intent(
        "candidate.bin", BytesIO(b"candidate"), before_write=record_intent
    )
    assert recorded == [saved]
    with encrypted.open(saved) as source:
        assert source.read() == b"candidate"
    with encrypted.open(original) as source:
        assert source.read() == b"original"


@pytest.mark.unit
def test_rejected_save_intent_creates_no_candidate(tmp_path: Path) -> None:
    storage = EncryptedStorage(location=tmp_path, master_key=b"k" * 32)

    def expired_fence(name: str) -> None:
        raise RuntimeError("Expired execution fence")

    with pytest.raises(RuntimeError, match="Expired execution fence"):
        storage.save_with_intent(
            "candidate.bin", BytesIO(b"private"), before_write=expired_fence
        )
    assert not storage.exists("candidate.bin")
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.unit
def test_interrupted_publication_preserves_exact_recorded_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from endoreg_db.utils.encryption import encrypted as storage_module

    storage = EncryptedStorage(location=tmp_path, master_key=b"k" * 32)
    recorded: list[str] = []
    publish = storage_module.atomic_move_file

    def publish_then_interrupt(*, source: Path, destination: Path) -> None:
        publish(source=source, destination=destination)
        raise SystemExit("Worker interrupted after publication")

    monkeypatch.setattr(storage_module, "atomic_move_file", publish_then_interrupt)
    with pytest.raises(SystemExit, match="Worker interrupted"):
        storage.save_with_intent(
            "candidate.bin", BytesIO(b"private"), before_write=recorded.append
        )
    assert recorded == ["candidate.bin"]
    assert storage.exists(recorded[0])
    with storage.open(recorded[0]) as source:
        assert source.read() == b"private"


@pytest.mark.unit
def test_save_intent_rejects_overwriting_existing_artifact(tmp_path: Path) -> None:
    storage = EncryptedStorage(
        location=tmp_path, master_key=b"k" * 32, allow_overwrite=True
    )
    storage.save("candidate.bin", BytesIO(b"original"))
    recorded: list[str] = []
    with pytest.raises(FileExistsError, match="new artifact"):
        storage.save_with_intent(
            "candidate.bin", BytesIO(b"replacement"), before_write=recorded.append
        )
    assert recorded == []
    with storage.open("candidate.bin") as source:
        assert source.read() == b"original"


@pytest.mark.unit
@pytest.mark.parametrize("payload_size", [32, 37, 96, 101])
def test_encrypted_layout_and_range_reads_do_not_require_full_plaintext(
    payload_size: int,
) -> None:
    master_key = b"k" * 32
    plaintext = bytes(index % 251 for index in range(payload_size))
    encrypted = BytesIO()
    encrypt_stream(
        BytesIO(plaintext),
        encrypted,
        master_key=master_key,
        chunk_size=32,
    )

    encrypted.seek(0)
    layout = inspect_encrypted_file_layout(encrypted)
    assert layout.plaintext_size == payload_size
    assert layout.chunk_count == (payload_size + 31) // 32

    start = min(29, payload_size - 1)
    end = min(start + 9, payload_size - 1)
    encrypted.seek(0)
    selected = b"".join(
        iter_decrypted_byte_range(
            encrypted,
            master_key=master_key,
            start=start,
            end=end,
            output_chunk_size=3,
            layout=layout,
        )
    )

    assert selected == plaintext[start : end + 1]


def _encrypted_fixture(payload: bytes, version: int) -> bytes:
    master_key = b"k" * 32
    if version == 1:
        return legacy_v1_encrypted(payload, master_key, chunk_size=32)
    destination = BytesIO()
    encrypt_stream(BytesIO(payload), destination, master_key=master_key, chunk_size=32)
    return destination.getvalue()


@pytest.mark.unit
@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("payload_size", [0, 1, 32, 33, 64, 69])
def test_layout_and_index_preserve_record_geometry(
    version: int, payload_size: int
) -> None:
    data = _encrypted_fixture(bytes(payload_size), version)
    source = BytesIO(data)
    _, encoded_header = read_header(source)
    data_offset = source.tell()
    source.seek(0)
    layout = inspect_encrypted_file_layout(source)
    full_chunks, remainder = divmod(payload_size, 32)
    partial_terminal = bool(remainder) or (version == 2 and payload_size == 0)
    expected_sizes = [32] * full_chunks + ([remainder] if partial_terminal else [])
    assert layout.plaintext_size == payload_size
    assert layout.chunk_count == len(expected_sizes)
    assert layout.data_offset == data_offset
    assert source.tell() == (
        data_offset + full_chunks * 52 + 4 if partial_terminal else len(data)
    )

    header, actual_header, index, actual_size = build_chunk_index(BytesIO(data))
    assert header.version == version and actual_header == encoded_header
    assert actual_size == payload_size
    assert [
        (
            entry.counter,
            entry.ciphertext_offset,
            entry.ciphertext_length,
            entry.plaintext_offset,
            entry.plaintext_length,
        )
        for entry in index
    ] == [
        (counter, data_offset + counter * 52 + 4, size + 16, counter * 32, size)
        for counter, size in enumerate(expected_sizes)
    ]


@pytest.mark.unit
@pytest.mark.parametrize("version", [1, 2])
def test_layout_rejects_partial_record_extent_and_length_disagreement(
    version: int,
) -> None:
    data = _encrypted_fixture(bytes(33), version)
    with pytest.raises(ValueError, match="Encrypted final chunk record is truncated"):
        inspect_encrypted_file_layout(BytesIO(data[:-2]))

    partial_record = len(data) - 21
    invalid_size = (
        data[:partial_record] + (18).to_bytes(4, "big") + data[partial_record + 4 :]
    )
    with pytest.raises(
        ValueError, match="Encrypted final chunk length does not match file size"
    ):
        inspect_encrypted_file_layout(BytesIO(invalid_size))


@pytest.mark.unit
def test_encrypted_range_rejects_tampered_chunk_geometry() -> None:
    master_key = b"k" * 32
    encrypted = BytesIO()
    encrypt_stream(
        BytesIO(b"a" * 40),
        encrypted,
        master_key=master_key,
        chunk_size=32,
    )
    encrypted.seek(0)
    layout = inspect_encrypted_file_layout(encrypted)
    encrypted.seek(layout.data_offset)
    encrypted.write(b"\x00\x00\x00\x01")
    encrypted.seek(0)

    with pytest.raises(ValueError, match="chunk geometry"):
        b"".join(
            iter_decrypted_byte_range(
                encrypted,
                master_key=master_key,
                start=0,
                end=3,
                layout=layout,
            )
        )


def _write_encrypted_file(
    path: Path,
    *,
    plaintext: bytes,
    master_key: bytes,
    chunk_size: int,
) -> None:
    with path.open("wb") as destination:
        encrypt_stream(
            BytesIO(plaintext),
            destination,
            master_key=master_key,
            chunk_size=chunk_size,
        )


@pytest.mark.unit
def test_encrypted_storage_yields_bounded_range_chunks(tmp_path: Path) -> None:
    master_key = b"k" * 32
    plaintext = bytes(index % 251 for index in range(4 * 1024 * 1024 + 37))
    encrypted_path = tmp_path / "video.mp4"
    _write_encrypted_file(
        encrypted_path,
        plaintext=plaintext,
        master_key=master_key,
        chunk_size=1024 * 1024,
    )
    storage = EncryptedStorage(location=tmp_path, master_key=master_key)
    chunks = list(
        storage.iter_decrypted_range(
            encrypted_path.name,
            start=0,
            end=len(plaintext) - 1,
            chunk_size=64 * 1024,
        )
    )
    assert b"".join(chunks) == plaintext
    assert all(0 < len(chunk) <= 64 * 1024 for chunk in chunks)


@pytest.mark.unit
def test_encrypted_storage_reads_subrange_across_chunks(tmp_path: Path) -> None:
    master_key = b"k" * 32
    plaintext = b"cross-chunk-storage-range"
    encrypted_path = tmp_path / "video.mp4"
    _write_encrypted_file(
        encrypted_path,
        plaintext=plaintext,
        master_key=master_key,
        chunk_size=8,
    )
    storage = EncryptedStorage(location=tmp_path, master_key=master_key)
    selected = b"".join(
        storage.iter_decrypted_range(
            encrypted_path.name,
            start=3,
            end=20,
            chunk_size=4,
        )
    )
    assert selected == plaintext[3:21]
