# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Iterable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import IO, Any, Protocol, cast

import pytest
from django.test import TestCase
from rest_framework.response import Response

from endoreg_db.models.media.pdf.raw_pdf import RawPdfFile
from endoreg_db.utils.encryption.encrypted import MAGIC as LX_ENCRYPTED_MAGIC
from endoreg_db.utils.paths import get_runtime_paths, protected_media_root


class _ReportStorageReader(Protocol):
    def get_plaintext_size(self, name: str) -> int: ...

    def iter_decrypted_range(
        self,
        name: str,
        *,
        start: int,
        end: int,
        chunk_size: int,
    ) -> Iterator[bytes]: ...


class FakeStorage:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload

    def get_plaintext_size(self, name: str) -> int:
        return len(self.payload)

    def iter_decrypted_range(
        self,
        name: str,
        *,
        start: int,
        end: int,
        chunk_size: int,
    ) -> Iterator[bytes]:
        selected = self.payload[start : end + 1]
        for offset in range(0, len(selected), chunk_size):
            yield selected[offset : offset + chunk_size]


class StubFieldFile:
    def __init__(self, storage: _ReportStorageReader, name: str) -> None:
        self.storage = storage
        self.name = name

    @property
    def size(self) -> int:
        return self.storage.get_plaintext_size(self.name)


class LocalStubFieldFile:
    def __init__(self, name: str) -> None:
        self.name = name
        self.file: IO[bytes] | None = None

    @property
    def path(self) -> str:
        return str((protected_media_root() / self.name).resolve())

    @property
    def size(self) -> int:
        return Path(self.path).stat().st_size

    def open(self, mode: str = "rb") -> None:
        self.file = open(self.path, mode)

    def close(self) -> None:
        if self.file is not None:
            self.file.close()
            self.file = None

    def chunks(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        with open(self.path, "rb") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                yield chunk


class TrackingPathManager:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.entered = False
        self.exited = False

    def __enter__(self) -> Path:
        self.entered = True
        return self.path

    def __exit__(
        self,
        exc_type: object,
        exc_value: object,
        traceback: object,
    ) -> None:
        self.exited = True


def _sync_streaming_body(response: object) -> bytes:
    from django.http import StreamingHttpResponse

    streaming_response = cast(StreamingHttpResponse, response)
    return b"".join(cast(Iterable[bytes], streaming_response.streaming_content))


def _patch_remote_report_manager(
    monkeypatch: pytest.MonkeyPatch,
    manager: TrackingPathManager,
) -> None:
    from endoreg_db.services.hub import remote_processed_report

    def materialize(*, report_id: int) -> TrackingPathManager:
        del report_id
        return manager

    monkeypatch.setattr(
        remote_processed_report,
        "materialize_remote_processed_report",
        materialize,
    )


@pytest.mark.parametrize("async_mode", [False, True])
def test_remote_processed_report_lifetime_ends_after_stream_consumption(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    async_mode: bool,
) -> None:
    from endoreg_db.utils.storage_streaming import BoundedStreamingHttpResponse
    from endoreg_db.views.report import report_stream

    path = tmp_path / "processed-report.pdf"
    payload = b"%PDF-1.4\nremote\n%%EOF\n"
    path.write_bytes(payload)
    manager = TrackingPathManager(path)
    _patch_remote_report_manager(monkeypatch, manager)

    response = report_stream._serve_remote_processed_report(
        report_id=17,
        range_header=None,
        disposition="inline",
        frontend_origin=None,
    )

    assert manager.entered is True
    assert manager.exited is False
    assert isinstance(response, BoundedStreamingHttpResponse)

    async def consume() -> bytes:
        return b"".join([chunk async for chunk in response])

    result = asyncio.run(consume()) if async_mode else _sync_streaming_body(response)
    assert result == payload
    assert manager.exited is True


def test_remote_processed_report_invalid_range_closes_materialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from endoreg_db.views.report import report_stream

    path = tmp_path / "processed-report.pdf"
    path.write_bytes(b"%PDF-1.4\nremote\n%%EOF\n")
    manager = TrackingPathManager(path)
    _patch_remote_report_manager(monkeypatch, manager)

    response = report_stream._serve_remote_processed_report(
        report_id=18,
        range_header="bytes=500-600",
        disposition="inline",
        frontend_origin=None,
    )

    assert response.status_code == 416
    assert manager.exited is True


def test_remote_processed_report_setup_failure_closes_materialization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from endoreg_db.views.report import report_stream

    manager = TrackingPathManager(tmp_path / "missing.pdf")
    _patch_remote_report_manager(monkeypatch, manager)

    with pytest.raises(FileNotFoundError):
        report_stream._serve_remote_processed_report(
            report_id=19,
            range_header=None,
            disposition="inline",
            frontend_origin=None,
        )

    assert manager.exited is True


class ReportStreamViewTests(TestCase):
    def test_pdf_stream_download_nginx_headers(self):
        from endoreg_db.views.report import report_stream as view_module

        storage_root = protected_media_root().resolve()
        storage_root.mkdir(parents=True, exist_ok=True)
        tmp_file_path: Path | None = None
        disk_path: Path | None = None
        monkeypatches = pytest.MonkeyPatch()
        try:
            with tempfile.NamedTemporaryFile(
                suffix=".pdf", dir=storage_root, delete=False
            ) as tmp:
                tmp.write(b"%PDF-1.4\n%test\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
                tmp.flush()
                tmp_file_path = Path(tmp.name)

            relative_name = tmp_file_path.relative_to(storage_root).as_posix()
            fake_file_field = LocalStubFieldFile(relative_name)
            fake_pdf_obj = SimpleNamespace(file=fake_file_field, processed_file=None)

            monkeypatches.setenv("SERVE_WITH_NGINX", "true")
            monkeypatches.setenv(
                "DJANGO_CORS_ALLOWED_ORIGINS",
                "http://frontend.test",
            )
            monkeypatches.setenv("NGINX_PROTECTED_MEDIA_URL", "/protected_media/")
            anonym_dir = get_runtime_paths().anonym_report
            disk_path = anonym_dir / relative_name
            disk_path.parent.mkdir(parents=True, exist_ok=True)
            disk_path.write_bytes(b"ciphertext-placeholder")

            resp = view_module._serve_with_nginx(
                fake_pdf_obj.file,
                disk_path,
                "application/pdf",
                disposition="attachment",
                frontend_origin="http://frontend.test",
            )
        finally:
            monkeypatches.undo()
            if tmp_file_path and tmp_file_path.exists():
                tmp_file_path.unlink(missing_ok=True)
            if disk_path and disk_path.exists():
                disk_path.unlink(missing_ok=True)

        assert resp is not None
        assert resp.status_code == 200
        assert "X-Accel-Redirect" in resp.headers
        assert resp["X-Accel-Redirect"].startswith("/protected_media/")
        assert resp["Content-Disposition"].startswith("attachment;")
        assert "filename=" in resp["Content-Disposition"]
        assert resp["X-Accel-Buffering"] == "no"

    def test_pdf_stream_range_uses_storage_api_hooks(self):
        from endoreg_db.views.report import report_stream as view_module

        payload = (b"%PDF-1.4\n" * 1024) + b"%%EOF\n"
        fake_storage = FakeStorage(payload)
        fake_field = StubFieldFile(fake_storage, "reports/test.pdf")

        response = view_module.build_eager_content_response(
            field_file=cast(Any, fake_field),
            content_type="application/pdf",
            file_size=len(payload),
            range_header="bytes=10-49",
            disposition="inline",
            filename="test.pdf",
        )

        assert response.status_code == 206
        assert response["Content-Range"] == f"bytes 10-49/{len(payload)}"
        assert _sync_streaming_body(response) == payload[10:50]

    def test_pdf_stream_encrypted_storage_falls_back_to_django_streaming(self):
        from endoreg_db.views.report import report_stream as view_module

        payload = (b"%PDF-1.4\n" * 32) + b"%%EOF\n"
        fake_storage = FakeStorage(payload)
        relative_name = "reports/encrypted.pdf"
        fake_field = StubFieldFile(fake_storage, relative_name)
        fake_pdf_obj = SimpleNamespace(file=fake_field, processed_file=fake_field)

        storage_dir = get_runtime_paths().anonym_report
        disk_path = storage_dir / relative_name
        disk_path.parent.mkdir(parents=True, exist_ok=True)
        disk_path.write_bytes(b"ciphertext-placeholder")
        monkeypatches = pytest.MonkeyPatch()
        try:
            monkeypatches.setenv("SERVE_WITH_NGINX", "true")
            nginx_response = view_module._serve_with_nginx(
                fake_pdf_obj.file,
                disk_path,
                "application/pdf",
                disposition="inline",
                frontend_origin=None,
            )
            response = view_module.build_eager_content_response(
                field_file=fake_pdf_obj.file,
                content_type="application/pdf",
                file_size=len(payload),
                range_header=None,
                disposition="inline",
                filename="encrypted.pdf",
            )
        finally:
            monkeypatches.undo()
            disk_path.unlink(missing_ok=True)

        assert nginx_response is None
        assert response.status_code == 200
        assert "X-Accel-Redirect" not in response.headers
        assert _sync_streaming_body(response) == payload

    def test_pdf_stream_encrypted_storage_does_not_offload_by_storage_name_only(self):
        from endoreg_db.views.report import report_stream as view_module

        payload = (b"%PDF-1.4\n" * 16) + b"%%EOF\n"
        fake_storage = FakeStorage(payload)
        relative_name = "reports/encrypted-present-on-disk.pdf"
        fake_field = StubFieldFile(fake_storage, relative_name)

        storage_dir = get_runtime_paths().anonym_report
        disk_path = storage_dir / relative_name
        disk_path.parent.mkdir(parents=True, exist_ok=True)
        disk_path.write_bytes(b"ciphertext-placeholder")
        fake_pdf_obj = SimpleNamespace(file=fake_field, processed_file=fake_field)

        monkeypatches = pytest.MonkeyPatch()
        try:
            monkeypatches.setenv("SERVE_WITH_NGINX", "true")
            monkeypatches.setenv("NGINX_PROTECTED_MEDIA_URL", "/protected_media/")
            nginx_response = view_module._serve_with_nginx(
                fake_pdf_obj.file,
                disk_path,
                "application/pdf",
                disposition="inline",
                frontend_origin=None,
            )
            response = view_module.build_eager_content_response(
                field_file=fake_pdf_obj.file,
                content_type="application/pdf",
                file_size=len(payload),
                range_header=None,
                disposition="inline",
                filename=relative_name,
            )
        finally:
            monkeypatches.undo()
            disk_path.unlink(missing_ok=True)

        assert nginx_response is None
        cast(Response, response)
        assert response.status_code == 200
        assert "X-Accel-Redirect" not in response.headers
        assert _sync_streaming_body(response) == payload

    def test_pdf_stream_local_lxenc_file_without_decrypting_storage_is_rejected(self):
        from endoreg_db.views.report import report_stream as view_module

        storage_dir = protected_media_root().resolve()
        relative_name = "reports/local-ciphertext.pdf"
        disk_path = storage_dir / relative_name
        disk_path.parent.mkdir(parents=True, exist_ok=True)
        disk_path.write_bytes(LX_ENCRYPTED_MAGIC + b"ciphertext")
        fake_field = LocalStubFieldFile(relative_name)

        try:
            assert view_module.field_file_is_local_encrypted_without_reader(
                cast(Any, fake_field)
            )
        finally:
            disk_path.unlink(missing_ok=True)

    def test_pdf_stream_keeps_stale_raw_reference_for_offline_reconciliation(
        self,
    ):
        from endoreg_db.views.report import report_stream as view_module

        payload = b"%PDF-1.4\nraw-fallback\n%%EOF\n"
        storage_dir = protected_media_root().resolve()
        fallback_path = storage_dir / "sensitive_reports" / "raw-fallback-hash.pdf"
        fallback_path.parent.mkdir(parents=True, exist_ok=True)
        fallback_path.write_bytes(payload)

        fake_file_field = LocalStubFieldFile("sensitive_reports/missing.pdf")
        fake_pdf_obj = SimpleNamespace(
            pdf_hash="raw-fallback-hash",
            file=fake_file_field,
            processed_file=None,
        )

        try:
            recovered = view_module._pick_report_field_file(
                cast(RawPdfFile, fake_pdf_obj),
                "raw",
            )
            with pytest.raises(FileNotFoundError):
                view_module.field_file_size(cast(Any, recovered))
        finally:
            fallback_path.unlink(missing_ok=True)

        assert recovered is fake_pdf_obj.file
        assert recovered.name == "sensitive_reports/missing.pdf"

    def test_pdf_stream_keeps_stale_processed_reference_for_offline_reconciliation(
        self,
    ):
        from endoreg_db.views.report import report_stream as view_module

        payload = b"%PDF-1.4\nprocessed-fallback\n%%EOF\n"
        fallback_path = get_runtime_paths().anonym_report / "processed-hash.pdf"
        fallback_path.parent.mkdir(parents=True, exist_ok=True)
        fallback_path.write_bytes(payload)

        fake_processed_field = LocalStubFieldFile("processed_reports_final/missing.pdf")
        fake_pdf_obj = SimpleNamespace(
            pdf_hash="processed-hash",
            file=None,
            processed_file=fake_processed_field,
        )

        try:
            recovered = view_module._pick_report_field_file(
                cast(RawPdfFile, fake_pdf_obj),
                "processed",
            )
            with pytest.raises(FileNotFoundError):
                view_module.field_file_size(cast(Any, recovered))
        finally:
            fallback_path.unlink(missing_ok=True)

        assert recovered is fake_pdf_obj.processed_file
        assert recovered.name == "processed_reports_final/missing.pdf"

    def test_pdf_stream_invalid_range_returns_416_with_content_range(self):
        from django.http import HttpResponse

        from endoreg_db.views.report import report_stream as view_module

        payload = (b"%PDF-1.4\n" * 4) + b"%%EOF\n"

        with pytest.raises(ValueError):
            view_module.parse_byte_range("bytes=500-600", len(payload))
        response = HttpResponse(status=416, content_type="application/pdf")
        response["Content-Range"] = f"bytes */{len(payload)}"
        response["Accept-Ranges"] = "bytes"

        assert response.status_code == 416
        assert response["Content-Range"] == f"bytes */{len(payload)}"
        assert response["Accept-Ranges"] == "bytes"
