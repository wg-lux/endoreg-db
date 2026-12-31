from __future__ import annotations

import ast
import logging
import re
from pathlib import Path
from typing import Any, Protocol, cast
from unittest.mock import patch

import pytest
from django.conf import settings

from endoreg_db import tasks
from endoreg_db.exceptions import (
    MediaOperationDeferred as CentralMediaOperationDeferred,
)
from endoreg_db.services.media.operation_gate import MediaOperationDeferred


class _TaskLike(Protocol):
    acks_late: bool
    reject_on_worker_lost: bool | None
    track_started: bool

    def retry(self, *args: Any, **kwargs: Any) -> object: ...


def _current_task(task: object) -> _TaskLike:
    getter = getattr(task, "_get_current_object", None)
    if callable(getter):
        return cast(_TaskLike, getter())
    return cast(_TaskLike, task)


def test_job_tasks_are_configured_for_worker_loss_redelivery() -> None:
    celery_tasks = [
        tasks.run_video_post_validation_rebuild_task,
        tasks.video_hls_materialization,
        tasks.run_video_temporal_inference_task,
        tasks.run_model_training_task,
        tasks.process_upload_job,
        tasks.refresh_audit_ledger_integrity_status_task,
    ]

    for task in celery_tasks:
        current = _current_task(task)
        assert current.acks_late is True
        assert current.reject_on_worker_lost is True
        assert current.track_started is True


def test_celery_defaults_bound_worker_memory_pressure() -> None:
    assert settings.CELERY_RESULT_BACKEND is None
    assert settings.CELERY_TASK_IGNORE_RESULT is True
    assert settings.CELERY_WORKER_PREFETCH_MULTIPLIER == 1
    assert settings.CELERY_TASK_TRACK_STARTED is True
    assert settings.CELERY_TASK_SOFT_TIME_LIMIT < settings.CELERY_TASK_TIME_LIMIT


@pytest.mark.no_db
def test_hls_materialization_routes_to_single_ffmpeg_media_lane() -> None:
    queue = settings.CELERY_FFMPEG_MEDIA_QUEUE
    assert settings.CELERY_TASK_ROUTES[
        "endoreg_db.tasks.video_hls_materialization"
    ] == {
        "queue": queue,
        "routing_key": queue,
    }

    devenv_source = Path("devenv.nix").read_text(encoding="utf-8")
    for worker in ("pipeline", "ffmpeg", "inference"):
        worker_task = re.search(
            rf'"celery:worker:{worker}" = \{{(.*?)\n    \}};',
            devenv_source,
            flags=re.DOTALL,
        )
        assert worker_task is not None
        assert "--pool=prefork" in worker_task.group(1)
        assert "--max-tasks-per-child=1" in worker_task.group(1)


def test_task_module_defers_service_imports_until_execution() -> None:
    source = Path(tasks.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)

    top_level_imports = [
        node for node in tree.body if isinstance(node, ast.Import | ast.ImportFrom)
    ]
    imported_modules = {
        node.module
        for node in top_level_imports
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }

    assert not any(module.startswith("services.") for module in imported_modules)


def test_retired_frame_extraction_task_is_not_registered() -> None:
    # Frame files are export-only; no worker may consume a frame extraction queue.
    assert not hasattr(tasks, "run_frame_extraction_request_task")


def test_video_post_validation_rebuild_task_delegates_with_normalized_args() -> None:
    with patch(
        "endoreg_db.services.jobs.video_post_validation_jobs."
        "_run_video_post_validation_rebuild",
        return_value=True,
    ) as runner:
        result = cast(Any, tasks.run_video_post_validation_rebuild_task).run(
            "42",
            only_validated=1,
            history_id="7",
        )

    assert result is True
    runner.assert_called_once_with(42, only_validated=True, history_id=7)


@pytest.mark.parametrize(
    ("task", "service_path", "args", "kwargs", "job_name"),
    [
        (
            tasks.run_video_reimport_task,
            "endoreg_db.services.jobs.video_reimport_jobs._run_video_reimport_job",
            ("42",),
            {},
            "video_reimport",
        ),
        (
            tasks.run_video_anonymization_correction_task,
            "endoreg_db.services.jobs.video_correction_jobs."
            "run_video_anonymization_correction",
            ("42", "7"),
            {},
            "video_anonymization_correction",
        ),
        (
            tasks.run_video_post_validation_rebuild_task,
            "endoreg_db.services.jobs.video_post_validation_jobs."
            "_run_video_post_validation_rebuild",
            ("42",),
            {"only_validated": 1, "history_id": "7"},
            "video_post_validation_rebuild",
        ),
        (
            tasks.video_hls_materialization,
            "endoreg_db.services.streaming.hls_media.materialize_video_hls",
            ("42",),
            {
                "artifact_kind": "processed",
                "force": False,
                "reserved_artifact_id": 7,
                "reservation_key_id": "11111111-1111-1111-1111-111111111111",
            },
            "video_hls_materialization",
        ),
    ],
)
def test_media_tasks_share_retry_contract_when_media_busy(
    task: object,
    service_path: str,
    args: tuple[object, ...],
    kwargs: dict[str, object],
    job_name: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    deferred = MediaOperationDeferred("active stream")
    retry_exc = RuntimeError("retry requested")
    current_task = _current_task(task)

    with (
        caplog.at_level(logging.INFO, logger="endoreg_db.jobs"),
        patch(service_path, side_effect=deferred),
        patch.object(current_task, "retry", side_effect=retry_exc) as retry,
        pytest.raises(RuntimeError, match="retry requested"),
    ):
        cast(Any, task).run(*args, **kwargs)

    retry.assert_called_once_with(exc=deferred, countdown=60, max_retries=20)
    event = getattr(caplog.records[-1], "structured_event", {})
    assert event["event"] == "job.retry_scheduled"
    assert event["job_name"] == job_name
    assert event["error_code"] == "media_operation_deferred"
    assert event["retryable"] is True
    assert event["countdown_seconds"] == 60
    assert "subject_id_sha256" in event
    assert "active stream" not in caplog.text


def test_job_boundary_preserves_unknown_error_without_retry() -> None:
    sentinel = RuntimeError("unknown job failure")
    current_task = _current_task(tasks.run_video_post_validation_rebuild_task)

    with (
        patch(
            "endoreg_db.services.jobs.video_post_validation_jobs."
            "_run_video_post_validation_rebuild",
            side_effect=sentinel,
        ),
        patch.object(current_task, "retry") as retry,
        pytest.raises(RuntimeError) as exc_info,
    ):
        cast(Any, tasks.run_video_post_validation_rebuild_task).run("42")

    assert exc_info.value is sentinel
    retry.assert_not_called()


def test_media_operation_deferred_public_import_remains_compatible() -> None:
    assert MediaOperationDeferred is CentralMediaOperationDeferred


def test_video_hls_materialization_task_delegates_with_normalized_args() -> None:
    class _Result:
        def as_dict(self) -> dict[str, object]:
            return {"video_id": 42, "status": "materialized"}

    with patch(
        "endoreg_db.services.streaming.hls_media.materialize_video_hls",
        return_value=_Result(),
    ) as runner:
        result = cast(Any, tasks.video_hls_materialization).run(
            "42",
            artifact_kind="processed",
            force=1,
            reserved_artifact_id=7,
            reservation_key_id="11111111-1111-1111-1111-111111111111",
        )

    assert result == {"video_id": 42, "status": "materialized"}
    runner.assert_called_once_with(
        42,
        artifact_kind="processed",
        force=True,
        reserved_artifact_id=7,
        reservation_key_id="11111111-1111-1111-1111-111111111111",
    )


def test_video_hls_materialization_task_requires_reservation_identity() -> None:
    with pytest.raises(ValueError, match="durable reservation identity"):
        cast(Any, tasks.video_hls_materialization).run("42")


@pytest.mark.parametrize("hls", [False, True])
def test_database_outage_retries_import_and_hls_delivery(hls: bool) -> None:
    from django.db import OperationalError

    task = (
        tasks.video_hls_materialization if hls else tasks.run_video_upload_import_task
    )
    service = (
        "endoreg_db.services.streaming.hls_media.materialize_video_hls"
        if hls
        else "endoreg_db.services.hub.ingest.run_video_upload_import_job"
    )
    with (
        patch(service, side_effect=OperationalError("private database details")),
        patch.object(
            _current_task(task), "retry", side_effect=RuntimeError("scheduled")
        ) as retry,
        pytest.raises(RuntimeError, match="scheduled"),
    ):
        if hls:
            tasks.video_hls_materialization.run(
                42,
                "processed",
                False,
                7,
                "11111111-1111-1111-1111-111111111111",
            )
        else:
            tasks.run_video_upload_import_task.run("42")
    assert retry.call_args.kwargs["max_retries"] is None
    assert str(retry.call_args.kwargs["exc"]) == "database_unavailable"


def test_video_hls_materialization_redelivery_retries_active_attempt() -> None:
    class _Result:
        def as_dict(self) -> dict[str, object]:
            return {"video_id": 42, "status": "already_materializing"}

    current_task = _current_task(tasks.video_hls_materialization)
    retry_error = RuntimeError("retry scheduled")
    with (
        patch(
            "endoreg_db.services.streaming.hls_media.materialize_video_hls",
            return_value=_Result(),
        ),
        patch.object(current_task, "retry", side_effect=retry_error) as retry,
        pytest.raises(RuntimeError, match="retry scheduled"),
    ):
        cast(Any, tasks.video_hls_materialization).run(
            "42",
            reserved_artifact_id=7,
            reservation_key_id="11111111-1111-1111-1111-111111111111",
        )

    retry.assert_called_once()
    assert retry.call_args.kwargs["countdown"] == 60
    assert retry.call_args.kwargs["max_retries"] is None


def test_hls_validation_failure_is_terminal_and_next_task_continues() -> None:
    from endoreg_db.services.video_storage.workflow import (
        VideoStorageNormalizationError,
    )

    class _Result:
        def as_dict(self) -> dict[str, object]:
            return {"video_id": 43, "status": "materialized"}

    current_task = _current_task(tasks.video_hls_materialization)
    with (
        patch(
            "endoreg_db.services.streaming.hls_media.materialize_video_hls",
            side_effect=[
                VideoStorageNormalizationError("deterministic timeline drift"),
                _Result(),
            ],
        ),
        patch.object(current_task, "retry") as retry,
    ):
        failed = cast(Any, tasks.video_hls_materialization).run(
            "44",
            reserved_artifact_id=44,
            reservation_key_id="44444444-4444-4444-4444-444444444444",
        )
        subsequent = cast(Any, tasks.video_hls_materialization).run(
            "43",
            reserved_artifact_id=43,
            reservation_key_id="33333333-3333-3333-3333-333333333333",
        )

    assert failed == {
        "video_id": 44,
        "artifact_kind": "processed",
        "status": "failed_validation",
        "retryable": False,
    }
    assert subsequent == {"video_id": 43, "status": "materialized"}
    retry.assert_not_called()


def test_video_temporal_inference_task_delegates_with_bounded_defaults() -> None:
    with patch(
        "endoreg_db.services.video_files.temporal_inference.run_video_temporal_inference",
        return_value=True,
    ) as runner:
        result = cast(Any, tasks.run_video_temporal_inference_task).run(
            "42",
            "7",
            frame_source_mode="stream",
        )

    assert result is True
    runner.assert_called_once_with(
        42,
        model_meta_id=7,
        history_id=None,
        replace_prediction_segments=True,
        delete_frames_after=True,
        ocr_frame_fraction=0.001,
        ocr_cap=10,
        temporal_options={},
        test_run=False,
        n_test_frames=10,
        frame_source_mode="stream",
    )


@pytest.mark.parametrize("shared", [True, False])
def test_training_recovery_respects_artifact_visibility(shared: bool) -> None:
    from django.test import override_settings

    from endoreg_db.services.jobs import model_training_jobs as jobs

    with (
        override_settings(MODEL_TRAINING_SHARED_ARTIFACTS=shared),
        patch.object(jobs, "_mark_lost_model_training_runs") as recover,
        patch.object(jobs, "dispatch_due_model_training_retries", return_value=2),
        patch.object(jobs, "reconcile_model_training_artifacts") as verify,
    ):
        assert cast(Any, tasks.retry_due_model_training_runs_task).run() == 2
        recover.assert_called_once_with()
        assert verify.call_count == int(shared)


@pytest.mark.parametrize("command_kwargs", [None, {"dataset_id": 42}])
def test_model_training_task_delegates_and_returns_small_result(
    command_kwargs: dict[str, int] | None,
) -> None:
    args = () if command_kwargs is None else (command_kwargs,)

    with patch(
        "endoreg_db.services.jobs.model_training_jobs._execute_model_training_run",
        return_value=None,
    ) as runner:
        result = cast(Any, tasks.run_model_training_task).run("run-1", *args)

    assert result is True
    runner.assert_called_once_with(
        "run-1",
        command_kwargs=command_kwargs,
        raise_on_error=True,
    )


def test_upload_processing_task_delegates_with_normalized_job_id() -> None:
    with patch(
        "endoreg_db.services.hub.ingest.process_upload_job",
        return_value=True,
    ) as processor:
        result = cast(Any, tasks.process_upload_job).run(123)

    assert result is True
    processor.assert_called_once_with("123")


def test_refresh_audit_ledger_integrity_task_delegates_to_locked_refresh() -> None:
    payload = {"status": "verified"}

    with patch(
        "endoreg_db.services.audit.integrity."
        "refresh_audit_ledger_integrity_status_once",
        return_value=payload,
    ) as refresh:
        result = cast(Any, tasks.refresh_audit_ledger_integrity_status_task).run()

    assert result == payload
    refresh.assert_called_once_with()


def test_hls_worker_failure_hides_media_details(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import traceback

    from endoreg_db.utils.structured_logging import hash_identifier

    invalid_kind = "private.mp4 /path/to/secret token=private"
    with pytest.raises(RuntimeError, match="^hls_materialization_failed$") as failure:
        cast(Any, tasks.video_hls_materialization).run(
            42,
            artifact_kind=invalid_kind,
            reserved_artifact_id=1,
            reservation_key_id="11111111-1111-1111-1111-111111111111",
        )
    event = getattr(caplog.records[-1], "structured_event", {})
    assert event["subject_id_sha256"] == hash_identifier(42)
    assert event["error_code"] == "hls_materialization_failed"
    assert "private" not in caplog.text + "".join(
        traceback.format_exception(failure.value)
    )
