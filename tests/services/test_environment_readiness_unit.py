from __future__ import annotations

import os
from importlib import import_module

from pathlib import Path

import pytest
from pytest_django.fixtures import SettingsWrapper

from endoreg_db.utils.file_operations import ensure_directory, set_path_mode

readiness = import_module("endoreg_db.services.runtime.environment_readiness")


def test_native_report_snapshot_is_required_when_enabled(
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
) -> None:
    monkeypatch.setattr(
        settings,
        "REPORT_IMPORT_REQUIRE_NATIVE_SNAPSHOT",
        True,
        raising=False,
    )

    def capability_missing(name: str, contract: str) -> bool:
        return False

    monkeypatch.setattr(readiness, "has_native_capability", capability_missing)

    issues = readiness._check_report_native_snapshot_contract()

    assert [issue.code for issue in issues] == ["report_native_snapshot_unavailable"]


def test_native_report_snapshot_requirement_accepts_matching_capability(
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
) -> None:
    monkeypatch.setattr(
        settings,
        "REPORT_IMPORT_REQUIRE_NATIVE_SNAPSHOT",
        True,
        raising=False,
    )

    def capability_available(name: str, contract: str) -> bool:
        return True

    monkeypatch.setattr(readiness, "has_native_capability", capability_available)

    assert readiness._check_report_native_snapshot_contract() == []


def test_path_within_rejects_external_candidate() -> None:
    root = readiness.get_runtime_paths().runtime_root
    with pytest.raises(ValueError, match="outside runtime root"):
        readiness.ensure_within_runtime_root(root.parent / "outside" / "file")
    assert readiness.ensure_within_runtime_root(root / "sub" / "file") == (
        root / "sub" / "file"
    )


def test_check_directory_access_reports_missing_and_not_dir(tmp_path: Path) -> None:
    missing = (tmp_path / "missing-\udcff").resolve()
    assert readiness._check_directory_access(missing, code_prefix="data_root") == [
        readiness.ReadinessIssue(
            severity="critical",
            code="data_root_missing",
            message=f"Required directory does not exist: {missing}",
            path=str(missing),
        )
    ]

    file_path = Path(__file__).resolve()
    assert readiness._check_directory_access(file_path, code_prefix="data_root") == [
        readiness.ReadinessIssue(
            severity="critical",
            code="data_root_not_dir",
            message=f"Required path is not a directory: {file_path}",
            path=str(file_path),
        )
    ]


def test_check_directory_access_accepts_read_write_execute_directory(
    tmp_path: Path,
) -> None:
    assert readiness._check_directory_access(tmp_path, code_prefix="data_root") == []


@pytest.mark.skipif(
    os.getuid() == 0, reason="Root can bypass directory permission bits"
)
def test_check_directory_access_reports_real_permission_denials(tmp_path: Path) -> None:
    directory = ensure_directory(tmp_path / "required", dir_mode=0o700)
    set_path_mode(directory, 0)
    try:
        issues = readiness._check_directory_access(directory, code_prefix="data_root")
    finally:
        set_path_mode(directory, 0o700)

    assert [issue.code for issue in issues] == [
        "data_root_read_denied",
        "data_root_write_denied",
        "data_root_execute_denied",
    ]


def test_check_protected_media_contract_collects_all_critical_codes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(
        readiness,
        "get_media_url",
        lambda: "/media/",
    )
    monkeypatch.setattr(
        readiness,
        "get_protected_media_url",
        lambda: "/other/",
    )
    external_root = (tmp_path / "outside").resolve()
    monkeypatch.setattr(readiness, "get_protected_media_root", lambda: external_root)
    issues = readiness._check_protected_media_contract()
    assert [issue.code for issue in issues] == [
        "protected_media_root_mismatch",
        "protected_media_url_invalid",
        "media_url_public_mount",
        "media_url_mismatch",
        "protected_media_root_outside_storage_root",
    ]
    assert [issue.path for issue in issues] == [
        str(external_root),
        "/other/",
        "/media/",
        "/media/",
        str(external_root),
    ]
    assert all(issue.severity == "critical" for issue in issues)
