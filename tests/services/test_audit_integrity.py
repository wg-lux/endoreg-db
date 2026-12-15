from __future__ import annotations

# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false, reportUnknownArgumentType=false

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch
from django.db import OperationalError, connection, transaction
from django.utils import timezone
from typing import Any, cast

import pytest
from django.conf import settings

from endoreg_db.models.state.audit_ledger import (
    AuditIntegrityStatus,
    AuditLedger,
    LedgerHead,
)
from endoreg_db.services.audit.integrity import (
    get_audit_ledger_integrity_status,
    refresh_audit_ledger_integrity_status,
    refresh_audit_ledger_integrity_status_once,
)
from endoreg_db.tasks import (
    process_upload_job,
    refresh_audit_ledger_integrity_status_task,
    run_model_training_task,
    run_video_post_validation_rebuild_task,
    run_video_temporal_inference_task,
)


def test_celery_beat_routes_integrity_to_separate_queue():
    route = settings.CELERY_TASK_ROUTES[
        "endoreg_db.refresh_audit_ledger_integrity_status"
    ]
    beat_entry = settings.CELERY_BEAT_SCHEDULE["audit-ledger-integrity-refresh"]
    queue_names = {queue.name for queue in settings.CELERY_TASK_QUEUES}

    assert route["queue"] == settings.CELERY_MAINTENANCE_QUEUE
    assert beat_entry["task"] == "endoreg_db.refresh_audit_ledger_integrity_status"
    assert beat_entry["options"]["queue"] == settings.CELERY_MAINTENANCE_QUEUE
    assert "frame_extraction" not in queue_names
    assert "endoreg_db.frame_extraction_request" not in settings.CELERY_TASK_ROUTES
    assert settings.CELERY_FFMPEG_MEDIA_QUEUE in queue_names
    assert settings.CELERY_INFERENCE_QUEUE in queue_names
    assert settings.CELERY_TRAINING_QUEUE in queue_names
    assert settings.CELERY_BROKER_TRANSPORT_OPTIONS["visibility_timeout"] == 90000
    assert (
        settings.CELERY_TASK_ROUTES["endoreg_db.process_upload_job"]["queue"]
        == settings.CELERY_PIPELINE_QUEUE
    )
    assert (
        settings.CELERY_TASK_ROUTES["endoreg_db.video_post_validation_rebuild"]["queue"]
        == settings.CELERY_FFMPEG_MEDIA_QUEUE
    )
    assert (
        settings.CELERY_TASK_ROUTES["endoreg_db.video_temporal_inference"]["queue"]
        == settings.CELERY_INFERENCE_QUEUE
    )
    assert (
        settings.CELERY_TASK_ROUTES["endoreg_db.model_training"]["queue"]
        == settings.CELERY_TRAINING_QUEUE
    )


@pytest.mark.django_db
def test_status_defaults_to_unknown_without_scan_or_head():
    LedgerHead.objects.all().delete()

    payload = get_audit_ledger_integrity_status()

    assert payload == {
        "status": "unknown",
        "verified": False,
        "checked_at": None,
        "entry_count": None,
        "error": None,
        "source": "default",
        "ledger_head_hash": "0" * 64,
        "last_entry_id": None,
    }


@pytest.mark.django_db
@pytest.mark.parametrize("offset", [-86400, 86400])
def test_outdated_or_future_success_is_unknown(offset: int):
    refresh_audit_ledger_integrity_status()
    AuditIntegrityStatus.objects.update(
        checked_at=timezone.now() + timedelta(seconds=offset)
    )
    payload = get_audit_ledger_integrity_status()
    assert payload["source"] == "stale"
    assert payload["status"] == "unknown" and not payload["verified"]


@pytest.mark.django_db
def test_append_invalidates_previous_success():
    refresh_audit_ledger_integrity_status()
    AuditLedger.append_identity_commit(
        object_type="SensitiveMeta", object_pk="1", data={}
    )
    payload = get_audit_ledger_integrity_status()
    assert payload["source"] == "head_changed"
    assert payload["status"] == "unknown" and not payload["verified"]


@pytest.mark.django_db
def test_status_default_includes_current_ledger_head_snapshot():
    entry = AuditLedger.append_identity_commit(
        object_type="SensitiveMeta",
        object_pk="snapshot-1",
        data={"payload_hash": "snapshot", "examination_hash": "exam"},
    )
    assert entry is not None

    payload = get_audit_ledger_integrity_status()

    assert payload["source"] == "default"
    assert payload["ledger_head_hash"] == entry.hash
    assert payload["last_entry_id"] == str(entry.pk)


@pytest.mark.django_db
def test_refresh_persists_bad_status_when_verify_returns_false():
    entry = AuditLedger.append_identity_commit(
        object_type="SensitiveMeta", object_pk="1", data={}
    )
    AuditLedger.objects.filter(pk=entry.pk).update(data={"tampered": True})
    payload = refresh_audit_ledger_integrity_status()
    assert payload["ledger_head_hash"] == entry.hash
    assert payload["last_entry_id"] == str(entry.pk)

    cached = get_audit_ledger_integrity_status()
    assert payload["status"] == "failed"
    assert payload["verified"] is False
    assert payload["source"] == "refresh"
    assert cached["status"] == "failed"
    assert cached["verified"] is False


@pytest.mark.django_db
def test_refresh_persists_error_status_when_verify_errors():
    with patch.object(AuditLedger, "verify_snapshot", side_effect=RuntimeError("boom")):
        payload = refresh_audit_ledger_integrity_status()

    cached = get_audit_ledger_integrity_status()
    assert payload["status"] == "error"
    assert payload["verified"] is False
    assert payload["error"] == "RuntimeError"
    assert "boom" not in repr(cached)
    assert payload["ledger_head_hash"] is None
    assert cached["status"] == "error"


@pytest.mark.django_db(transaction=True)
def test_independent_worker_observes_committed_result_and_skips_locked_scan():
    refresh_audit_ledger_integrity_status()

    def worker() -> dict[str, Any]:
        try:
            return refresh_audit_ledger_integrity_status_once()
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=1) as pool:
        with transaction.atomic():
            AuditIntegrityStatus.objects.select_for_update().get(pk=1)
            result = pool.submit(worker).result(timeout=10)
            assert result["source"] == "skipped_locked" and result["verified"]
        assert pool.submit(worker).result(timeout=10)["source"] == "refresh"


@pytest.mark.django_db
def test_rollback_does_not_publish_verification():
    with transaction.atomic():
        refresh_audit_ledger_integrity_status()
        transaction.set_rollback(True)
    assert get_audit_ledger_integrity_status()["status"] == "unknown"


def test_refresh_task_delegates_to_locked_refresh():
    with patch(
        "endoreg_db.services.audit.integrity.refresh_audit_ledger_integrity_status_once",
        return_value={"status": "verified"},
    ) as refresh:
        payload = refresh_audit_ledger_integrity_status_task.run()

    assert payload == {"status": "verified"}
    refresh.assert_called_once_with()


def test_video_post_validation_task_delegates_to_runner():
    with patch(
        "endoreg_db.services.jobs.video_post_validation_jobs._run_video_post_validation_rebuild",
        return_value=True,
    ) as runner:
        result = cast(
            bool,
            cast(Any, run_video_post_validation_rebuild_task.run)(
                "42",
                only_validated=1,
            ),
        )

    assert result is True
    runner.assert_called_once_with(42, only_validated=True, history_id=None)


def test_video_temporal_inference_task_delegates_to_runner():
    with patch(
        "endoreg_db.services.video_files.temporal_inference.run_video_temporal_inference",
        return_value=True,
    ) as runner:
        result = cast(
            bool,
            cast(Any, run_video_temporal_inference_task.run)(
                "42",
                "7",
                history_id="3",
                replace_prediction_segments=1,
                delete_frames_after=0,
                ocr_frame_fraction="0.25",
                ocr_cap="4",
                temporal_options={"temporal_model": "markov"},
                test_run=1,
                n_test_frames="12",
            ),
        )

    assert result is True
    runner.assert_called_once_with(
        42,
        model_meta_id=7,
        history_id=3,
        replace_prediction_segments=True,
        delete_frames_after=False,
        ocr_frame_fraction=0.25,
        ocr_cap=4,
        temporal_options={"temporal_model": "markov"},
        test_run=True,
        n_test_frames=12,
    )


def test_model_training_task_delegates_to_runner():
    with patch(
        "endoreg_db.services.jobs.model_training_jobs._execute_model_training_run",
        return_value=None,
    ) as runner:
        result = run_model_training_task.run(
            "run-1",
            {"dataset_id": 42},
        )

    assert result is True
    runner.assert_called_once_with(
        "run-1",
        command_kwargs={"dataset_id": 42},
        raise_on_error=True,
    )


def test_upload_processing_task_delegates_to_hub_service():
    with patch(
        "endoreg_db.services.hub.ingest.process_upload_job",
        return_value=True,
    ) as processor:
        result = process_upload_job.run("123")

    assert result is True
    processor.assert_called_once_with("123")


def test_database_read_failure_never_discloses_sql(caplog: pytest.LogCaptureFixture):
    with patch.object(
        AuditIntegrityStatus.objects,
        "filter",
        side_effect=OperationalError("sensitive SQL"),
    ):
        result = get_audit_ledger_integrity_status()
    assert result["status"] == "error" and not result["verified"]
    assert result["error"] == "OperationalError"
    assert "sensitive SQL" not in repr(result) + caplog.text
