from __future__ import annotations

import pytest
from pytest import MonkeyPatch

from endoreg_db.utils.nginx_accel import build_nginx_accel_response


def test_nginx_accel_rejects_unsafe_relative_path() -> None:
    with pytest.raises(ValueError):
        build_nginx_accel_response(
            protected_relative_path="../escape.mp4",
            content_type="video/mp4",
        )


def test_nginx_accel_builds_internal_redirect_for_safe_path(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.setenv("NGINX_PROTECTED_MEDIA_URL", "/protected_media/")

    response = build_nginx_accel_response(
        protected_relative_path="streamable_videos/processed/test.mp4",
        content_type="video/mp4",
    )

    assert (
        response["X-Accel-Redirect"]
        == "/protected_media/streamable_videos/processed/test.mp4"
    )

    download = build_nginx_accel_response(
        protected_relative_path="reports/case-summary.pdf",
        content_type="application/pdf",
        filename="Klinik Bericht.pdf",
        disposition="attachment",
        buffering="yes",
        accept_ranges=False,
    )
    assert download["X-Accel-Redirect"] == "/protected_media/reports/case-summary.pdf"
    assert download["X-Accel-Buffering"] == "yes"
    assert (
        download["Content-Disposition"] == 'attachment; filename="Klinik Bericht.pdf"'
    )
    assert "Accept-Ranges" not in download
