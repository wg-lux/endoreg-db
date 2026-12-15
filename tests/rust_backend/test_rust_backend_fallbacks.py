from __future__ import annotations

from tests.helpers.pdf import render_single_page_pdf

# pyright: reportPrivateUsage=false

from pathlib import Path
from typing import NoReturn

import pytest

from endoreg_db.utils import rust_backend as backend


def raise_bad_frame_count(*args: object, **kwargs: object) -> NoReturn:
    raise ValueError("bad frame count")


def test_render_single_page_pdf_returns_valid_pdf_bytes() -> None:
    pdf_bytes = render_single_page_pdf("txt_sha256:abc123\nFirst line\nSecond line")

    assert pdf_bytes.startswith(b"%PDF-1.4\n")
    assert b"First line" in pdf_bytes
    assert b"Second line" in pdf_bytes
    assert pdf_bytes.rstrip().endswith(b"%%EOF")


def test_frame_and_storage_adapters_reuse_native_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    numbers = [1, 17, 900]
    records = [(n, f"frame_{n:07d}.jpg") for n in numbers]
    paths = [Path(name) for _, name in records]

    def parse(names: list[str]) -> list[int]:
        assert names == [path.name for path in paths]
        return numbers

    def build(
        names: list[str], *, relative_to: str | None, zero_based: bool
    ) -> list[tuple[int, str]]:
        assert parse(names) == numbers and relative_to is None and not zero_based
        return records

    def expected(count: int, ext: str) -> list[tuple[int, str]]:
        assert count == len(records) and ext == "jpg"
        return records

    policies = [("video", "processed", "encrypted")]
    monkeypatch.setattr(backend, "_storage_profile_policy_rows", lambda: policies)
    monkeypatch.setattr(backend, "_parse_extracted_frame_numbers", parse)
    monkeypatch.setattr(backend, "_build_frame_records", build)
    monkeypatch.setattr(backend, "_build_expected_frame_records", expected)

    assert backend.storage_profile_policy_rows() is policies
    assert backend.parse_extracted_frame_numbers(paths) is numbers
    assert backend.build_frame_records(paths) is records
    assert backend.build_expected_frame_records(len(records)) is records


def test_build_frame_records_returns_none_when_rust_backend_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def raise_bad_frame_name(*args: object, **kwargs: object) -> NoReturn:
        raise ValueError("bad frame name")

    frame_paths = [Path("/tmp/frame_0000001.jpg")]

    monkeypatch.setattr(
        backend,
        "_build_frame_records",
        raise_bad_frame_name,
    )

    assert backend.build_frame_records(frame_paths) is None


def test_build_expected_frame_records_returns_none_when_rust_backend_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        backend,
        "_build_expected_frame_records",
        raise_bad_frame_count,
    )

    assert backend.build_expected_frame_records(3) is None


def test_stable_file_identity_normalizes_native_values(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    test_file = tmp_path / "video.mp4"
    test_file.write_bytes(b"video")

    def native_identity(
        path: Path, chunk_size: int, master_keys: list[bytes]
    ) -> tuple[int, int, str]:
        return 5, 123, "a" * 64

    monkeypatch.setattr(
        backend,
        "_stable_file_identity",
        native_identity,
    )

    assert backend.stable_file_identity(test_file) == (
        5,
        123,
        "a" * 64,
    )


def test_stable_file_identity_fails_loudly_on_native_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    test_file = tmp_path / "video.mp4"
    test_file.write_bytes(b"video")

    def raise_changed_file(
        path: Path, chunk_size: int, master_keys: list[bytes]
    ) -> NoReturn:
        raise OSError("file changed")

    monkeypatch.setattr(
        backend,
        "_stable_file_identity",
        raise_changed_file,
    )

    with pytest.raises(RuntimeError, match="stable_file_identity failed"):
        backend.stable_file_identity(test_file)


def test_batch_stable_file_identities_use_bounded_processor(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    first = tmp_path / "first.mp4"
    second = tmp_path / "second.mp4"

    class FakeBatchProcessor:
        def __init__(self, worker_count: int) -> None:
            assert worker_count == 2
            self.worker_count = worker_count

        def stable_file_identities(
            self,
            paths: list[Path],
            chunk_size: int,
            master_keys: list[bytes],
        ) -> list[tuple[int, int, str]]:
            assert paths == [first, second]
            assert chunk_size == 4096
            return [(1, 11, "a" * 64), (2, 22, "b" * 64)]

    monkeypatch.setattr(
        backend,
        "_batch_processor_factory",
        FakeBatchProcessor,
    )

    assert backend.stable_file_identities(
        [first, second],
        worker_count=2,
        chunk_size=4096,
    ) == (
        (1, 11, "a" * 64),
        (2, 22, "b" * 64),
    )


def test_batch_stable_file_identities_fails_loudly_on_native_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    class FailingBatchProcessor:
        def __init__(self, worker_count: int) -> None:
            self.worker_count = worker_count

        def stable_file_identities(
            self,
            paths: list[Path],
            chunk_size: int,
            master_keys: list[bytes],
        ) -> list[tuple[int, int, str]]:
            raise OSError("source changed")

    monkeypatch.setattr(
        backend,
        "_batch_processor_factory",
        FailingBatchProcessor,
    )

    with pytest.raises(RuntimeError, match="batch stable file identity failed"):
        backend.stable_file_identities(
            [tmp_path / "video.mp4"],
            worker_count=1,
        )


def test_native_capabilities_are_normalized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def capabilities() -> list[tuple[str, str, str]]:
        return [
            (
                "report_source_snapshot",
                "report_source_snapshot_v1",
                "0.1.0",
            )
        ]

    monkeypatch.setattr(
        backend,
        "_native_capabilities",
        capabilities,
    )

    assert backend.native_capabilities() == (
        ("report_source_snapshot", "report_source_snapshot_v1", "0.1.0"),
    )
    assert backend.has_native_capability(
        "report_source_snapshot",
        "report_source_snapshot_v1",
    )


def test_missing_extension_disables_optional_features_and_blocks_transitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(backend, "_native_capabilities", None)
    monkeypatch.setattr(backend, "_build_frame_records", None)

    assert backend.native_capabilities() == ()
    assert backend.build_frame_records([Path("frame_0000001.jpg")]) is None
    with pytest.raises(RuntimeError, match="import_processing_stack_v1"):
        backend.new_import_processing_stack("reference", "video")
    with pytest.raises(RuntimeError, match="status_transition_v2"):
        backend.decide_status_transition(machine="video", current="", target="pending")
