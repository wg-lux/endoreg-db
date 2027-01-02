from __future__ import annotations

import json
from collections.abc import Mapping
from contextlib import ExitStack
from io import StringIO
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from endoreg_db.management.commands import check_system_health as health_command
from endoreg_db.utils.paths import EndoregPathsModel


def _prepare_health_paths(tmp_path: Path) -> EndoregPathsModel:
    paths = EndoregPathsModel.from_root(tmp_path)
    paths.ensure_directories()
    return paths


def _health_command_patches(
    *,
    tmp_path: Path,
    audit_status: Mapping[str, object],
):
    paths = _prepare_health_paths(tmp_path)
    return [
        patch.object(health_command, "get_runtime_paths", return_value=paths),
        patch.object(
            health_command,
            "get_protected_media_root",
            return_value=paths.storage,
        ),
        patch.object(
            health_command,
            "get_protected_media_url",
            return_value="/protected_media/",
        ),
        patch.object(
            health_command, "get_deployment_role", return_value="local_study_server"
        ),
        patch.object(health_command, "transfer_api_enabled", return_value=False),
        patch.object(health_command, "check_environment_readiness", return_value=[]),
        patch.object(
            health_command,
            "_upload_job_failure_stats",
            return_value={
                "failed": 0,
                "lost": 0,
                "retrying": 0,
                "retry_due": 0,
                "retry_exhausted": 0,
                "error": None,
            },
        ),
        patch.object(
            health_command,
            "hls_materialization_stats",
            return_value={
                "queued": 0,
                "materializing": 0,
                "ready": 0,
                "repair_attempted": 0,
                "unresolved_failed": 0,
                "failed": 0,
                "stale_in_flight": 0,
                "stale_timeout_seconds": 30 * 60,
                "error": None,
            },
        ),
        patch.object(
            health_command,
            "_anonymization_processing_stats",
            return_value={
                "failed_videos": 0,
                "failed_reports": 0,
                "stale_video_histories": 0,
                "stale_timeout_seconds": 7 * 60 * 60,
                "error": None,
            },
        ),
        patch.object(
            health_command,
            "_upload_source_cleanup_stats",
            return_value={
                "failed": 0,
                "stale_eligible": 0,
                "stale_deleting": 0,
                "ledger_mismatches": 0,
                "unusually_large_blocked": 0,
                "eligible_max_age_seconds": 24 * 60 * 60,
                "deleting_max_age_seconds": 60 * 60,
                "large_blocked_bytes": 2 * 1024 * 1024 * 1024,
                "error": None,
            },
        ),
        patch.object(
            health_command,
            "_storage_free_stats",
            return_value={
                "path": str(paths.storage),
                "total_bytes": 4 * 1024 * 1024 * 1024,
                "used_bytes": 1024,
                "free_bytes": 3 * 1024 * 1024 * 1024,
                "free_ratio": 0.75,
            },
        ),
        patch.object(
            health_command,
            "get_audit_ledger_integrity_status",
            return_value=audit_status,
        ),
        override_settings(MEDIA_ROOT=str(paths.storage)),
    ]


def _run_health_with_patches(
    tmp_path: Path,
    audit_status: Mapping[str, object],
) -> dict[str, Any]:
    output = StringIO()
    patches = _health_command_patches(tmp_path=tmp_path, audit_status=audit_status)
    with ExitStack() as stack:
        for active_patch in patches:
            stack.enter_context(active_patch)
        call_command("check_system_health", "--json", stdout=output)
    return cast(dict[str, Any], json.loads(output.getvalue()))


@pytest.mark.django_db
def test_check_system_health_includes_verified_audit_ledger_status(tmp_path: Path):
    audit_status = {
        "status": "verified",
        "verified": True,
        "checked_at": "2026-05-06T12:00:00+00:00",
        "entry_count": 3,
        "error": None,
        "source": "cache",
    }

    payload = _run_health_with_patches(tmp_path, audit_status)

    assert payload["checks"]["local_study_server_audit_ledger_integrity_verified"]
    assert payload["local_study_server"]["audit_ledger_integrity"] == audit_status


@pytest.mark.django_db
def test_check_system_health_rejects_local_profile_on_unverified_audit_ledger(
    tmp_path: Path,
):
    audit_status = {
        "status": "failed",
        "verified": False,
        "checked_at": "2026-05-06T12:00:00+00:00",
        "entry_count": 3,
        "error": "chain mismatch",
        "source": "cache",
    }
    output = StringIO()
    patches = _health_command_patches(tmp_path=tmp_path, audit_status=audit_status)

    with ExitStack() as stack:
        for active_patch in patches:
            stack.enter_context(active_patch)
        with pytest.raises(CommandError):
            call_command("check_system_health", "--json", stdout=output)

    payload = cast(dict[str, Any], json.loads(output.getvalue()))
    assert not payload["checks"]["local_study_server_audit_ledger_integrity_verified"]
    assert payload["local_study_server"]["audit_ledger_integrity"] == audit_status


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stats", "failed_check"),
    [
        (
            {
                "failed_videos": 1,
                "failed_reports": 0,
                "stale_video_histories": 0,
                "stale_timeout_seconds": 7 * 60 * 60,
                "error": None,
            },
            "local_study_server_no_failed_anonymization",
        ),
        (
            {
                "failed_videos": 0,
                "failed_reports": 0,
                "stale_video_histories": 1,
                "stale_timeout_seconds": 7 * 60 * 60,
                "error": None,
            },
            "local_study_server_no_stale_video_processing",
        ),
    ],
)
def test_check_system_health_fails_closed_for_anonymization_processing(
    tmp_path: Path,
    stats: Mapping[str, object],
    failed_check: str,
):
    audit_status = {
        "status": "verified",
        "verified": True,
        "checked_at": "2026-05-06T12:00:00+00:00",
        "entry_count": 3,
        "error": None,
        "source": "cache",
    }
    output = StringIO()
    patches = _health_command_patches(tmp_path=tmp_path, audit_status=audit_status)

    with ExitStack() as stack:
        for active_patch in patches:
            stack.enter_context(active_patch)
        stack.enter_context(
            patch.object(
                health_command,
                "_anonymization_processing_stats",
                return_value=stats,
            )
        )
        with pytest.raises(CommandError, match=failed_check):
            call_command("check_system_health", "--json", stdout=output)

    payload = cast(dict[str, Any], json.loads(output.getvalue()))
    assert payload["checks"][failed_check] is False
    assert payload["local_study_server"]["anonymization_processing"] == stats


@pytest.mark.django_db
def test_check_system_health_fails_closed_for_upload_source_cleanup_attention(
    tmp_path: Path,
) -> None:
    audit_status = {
        "status": "verified",
        "verified": True,
        "checked_at": "2026-05-06T12:00:00+00:00",
        "entry_count": 3,
        "error": None,
        "source": "cache",
    }
    cleanup_stats = {
        "failed": 1,
        "stale_eligible": 0,
        "stale_deleting": 0,
        "ledger_mismatches": 0,
        "unusually_large_blocked": 0,
        "eligible_max_age_seconds": 24 * 60 * 60,
        "deleting_max_age_seconds": 60 * 60,
        "large_blocked_bytes": 2 * 1024 * 1024 * 1024,
        "error": None,
    }
    output = StringIO()
    patches = _health_command_patches(tmp_path=tmp_path, audit_status=audit_status)

    with ExitStack() as stack:
        for active_patch in patches:
            stack.enter_context(active_patch)
        stack.enter_context(
            patch.object(
                health_command,
                "_upload_source_cleanup_stats",
                return_value=cleanup_stats,
            )
        )
        with pytest.raises(
            CommandError,
            match="local_study_server_no_failed_upload_source_cleanup",
        ):
            call_command("check_system_health", "--json", stdout=output)

    payload = cast(dict[str, Any], json.loads(output.getvalue()))
    assert payload["local_study_server"]["upload_source_cleanup"] == cleanup_stats


@pytest.mark.django_db
def test_hls_health_uses_one_snapshot_and_worker_deadline() -> None:
    from datetime import timedelta

    from endoreg_db.models import Center, VideoFile
    from endoreg_db.services.streaming.hls_media import HLS_IN_FLIGHT_STATUSES

    center = Center.objects.create(name="hls-health")
    stale = health_command.hls_materialization_stale_before() - timedelta(seconds=1)
    artifacts = health_command.VideoHlsArtifact.objects
    for status in HLS_IN_FLIGHT_STATUSES:
        video = VideoFile.objects.create(
            center=center, raw_video_hash=f"health-{status}"
        )
        artifacts.create(video=video, artifact_kind="processed", status=status)
        artifacts.create(video=video, artifact_kind="raw", status=status)
    artifacts.filter(artifact_kind="processed").update(updated_at=stale)
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    with CaptureQueriesContext(connection) as queries:
        stats = health_command.hls_materialization_stats()
    assert len(queries) == 1
    assert stats["stale_in_flight"] == len(HLS_IN_FLIGHT_STATUSES)
    assert all(stats[status] == 2 for status in HLS_IN_FLIGHT_STATUSES)


@pytest.mark.django_db
def test_hls_health_requires_later_ready_repair_of_same_kind() -> None:
    from endoreg_db.models import Center, VideoFile

    video = VideoFile.objects.create(
        center=Center.objects.create(name="hls-repair"), raw_video_hash="repair"
    )
    attempts = health_command.VideoHlsArtifact.objects.filter(video=video)

    def fail() -> None:
        attempts.create(
            video=video,
            artifact_kind="processed",
            status="failed",
            error_code="stale_attempt",
        )

    def snapshot() -> tuple[object, ...]:
        stats = health_command.hls_materialization_stats()
        return stats["failed"], stats["repair_attempted"], stats["unresolved_failed"]

    fail()
    attempts.create(
        video=video, artifact_kind="raw", status="ready", source_content_hash="a" * 64
    )
    assert snapshot() == (1, 0, 1)
    repair = attempts.create(
        video=video,
        artifact_kind="processed",
        status="queued",
        source_content_hash="b" * 64,
    )
    assert snapshot() == (1, 1, 1)
    attempts.filter(pk=repair.pk).update(status="ready")
    assert snapshot() == (1, 1, 0)
    fail()
    assert snapshot() == (2, 1, 1)
