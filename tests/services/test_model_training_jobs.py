# pyright: reportMissingTypeStubs=false
from __future__ import annotations

import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from pytest import MonkeyPatch

from endoreg_db.models import (
    AIDataSet,
    AIModelTrainingRun,
    Center,
    Frame,
    ImageClassificationAnnotation,
    InformationSource,
    Label,
    LabelVideoSegment,
    VideoFile,
    VideoState,
)
from endoreg_db.services.jobs import model_training_jobs, training_metrics
from endoreg_db.utils.file_operations import advisory_file_lock
from tests.helpers.media_states import create_media_state


def _phi_training_command_kwargs(
    dataset_yaml: Path, output_dir: Path
) -> dict[str, object]:
    return {
        "_command_name": "train_phi_region_detector",
        "dataset_yaml": str(dataset_yaml),
        "output_dir": str(output_dir),
        "base_model": "yolov8n.pt",
        "run_name": "worker-aaa",
        "epochs": 1,
        "batch_size": 2,
        "input_size": 512,
        "device": "cpu",
        "workers": 0,
        "patience": 1,
        "export_onnx": True,
        "confidence_threshold": 0.4,
        "nms_threshold": 0.5,
        "class_ids": "0",
    }


def _phi_training_run(command_kwargs: dict[str, object]) -> AIModelTrainingRun:
    return AIModelTrainingRun.objects.create(
        dataset=None,
        dataset_name="dataset.yml",
        dataset_type=AIDataSet.DATASET_TYPE_IMAGE,
        ai_model_type=model_training_jobs.MODEL_TRAINING_TARGET_PHI_REGION_DETECTOR,
        backbone_name="yolov8n.pt",
        feature_mode="yolo_onnx_detector",
        freeze_backbone=False,
        epochs=1,
        batch_size=2,
        labelset_version=1,
        treat_unlabeled_as_negative=False,
        request_payload={"training_target": "phi_region_detector"},
        command_kwargs=command_kwargs,
        status=AIModelTrainingRun.STATUS_QUEUED,
        server_instance_id=model_training_jobs.MODEL_TRAINING_SERVER_INSTANCE_ID,
    )


@pytest.mark.django_db
def test_stale_queued_model_training_run_enters_retry_wait() -> None:
    # Arrange
    run = _phi_training_run({"_command_name": "train_phi_region_detector"})
    AIModelTrainingRun.objects.filter(pk=run.pk).update(
        server_instance_id="previous-backend-process",
        updated_at=(
            timezone.now()
            - model_training_jobs.MODEL_TRAINING_LOST_TIMEOUT
            - timedelta(seconds=1)
        ),
    )

    # Act
    model_training_jobs._mark_lost_model_training_runs()

    # Assert
    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_RETRY_WAIT
    assert run.next_retry_at is not None
    assert "not acknowledged" in run.dispatch_error


@pytest.mark.django_db
def test_expired_running_model_training_run_is_lost_before_retry() -> None:
    # Arrange
    run = _phi_training_run({"_command_name": "train_phi_region_detector"})
    fence = model_training_jobs._claim_model_training_run(run.run_id)
    assert fence is not None
    expired_at = timezone.now() - timedelta(seconds=1)
    AIModelTrainingRun.objects.filter(pk=run.pk).update(
        heartbeat_at=expired_at,
        lease_expires_at=expired_at,
        updated_at=expired_at,
    )

    # Act
    model_training_jobs._mark_lost_model_training_runs()

    # Assert
    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_LOST
    assert run.finished_at is not None
    assert run.attempt_id is None
    assert run.owner_id == ""

    assert model_training_jobs._claim_model_training_run(run.run_id) is None
    # Act: a later reconciliation may schedule the explicit retry.
    model_training_jobs._mark_lost_model_training_runs()

    # Assert
    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_RETRY_WAIT
    assert run.next_retry_at is not None
    assert run.retry_count == 1


@pytest.mark.django_db
def test_dispatch_only_releases_due_training_retries() -> None:
    due, future = (_phi_training_run({}) for _ in range(2))
    for run, delta in [(due, -1), (future, 1)]:
        run.status = AIModelTrainingRun.STATUS_RETRY_WAIT
        run.next_retry_at = model_training_jobs._model_training_database_now(
            run.run_id
        ) + timedelta(minutes=delta)
        run.save()
    with TestCase.captureOnCommitCallbacks() as callbacks:
        assert model_training_jobs.dispatch_due_model_training_retries() == 1
        assert model_training_jobs.dispatch_due_model_training_retries() == 0
    assert len(callbacks) == 1
    due.refresh_from_db()
    future.refresh_from_db()
    assert due.status == AIModelTrainingRun.STATUS_QUEUED
    assert due.next_retry_at is None
    assert future.status == AIModelTrainingRun.STATUS_RETRY_WAIT


@pytest.mark.django_db
def test_failed_retry_launch_does_not_leave_run_queued(
    monkeypatch: MonkeyPatch,
) -> None:
    run = _phi_training_run({})
    run.status = AIModelTrainingRun.STATUS_RETRY_WAIT
    run.next_retry_at = model_training_jobs._model_training_database_now(
        run.run_id
    ) - timedelta(minutes=1)
    run.save()

    def fail_launch(run_id: str, *, command_kwargs: dict[str, object]) -> None:
        raise RuntimeError("launch failed before the dispatcher ran")

    monkeypatch.setattr(model_training_jobs, "_launch_model_training_run", fail_launch)

    assert model_training_jobs.dispatch_due_model_training_retries() == 0

    run.refresh_from_db()
    assert run.status != AIModelTrainingRun.STATUS_QUEUED
    assert run.status in {
        AIModelTrainingRun.STATUS_RETRY_WAIT,
        AIModelTrainingRun.STATUS_FAILED,
    }
    assert run.dispatch_error == "launch failed before the dispatcher ran"


@pytest.mark.django_db
def test_lost_training_with_exhausted_budget_stays_lost() -> None:
    run = _phi_training_run({"_command_name": "train_phi_region_detector"})
    run.status = AIModelTrainingRun.STATUS_LOST
    run.error = model_training_jobs._LEASE_EXPIRED
    run.retry_count = run.max_retries
    run.save()
    model_training_jobs._mark_lost_model_training_runs()
    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_LOST
    assert run.next_retry_at is None


@pytest.mark.django_db
def test_phi_retraining_worker_integrates_with_lx_anonymizer_and_persists_result(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    # Arrange
    from lx_anonymizer.text_detection import phi_region_detector_training

    dataset_yaml = tmp_path / "dataset.yml"
    dataset_yaml.write_text(
        "path: .\ntrain: images/train\nval: images/val\n", encoding="utf-8"
    )
    output_dir = tmp_path / "runs"
    command_kwargs = _phi_training_command_kwargs(dataset_yaml, output_dir)
    run = _phi_training_run(command_kwargs)
    captured_configs: list[
        phi_region_detector_training.PhiRegionDetectorTrainingConfig
    ] = []

    def fake_train_phi_region_detector(
        config: phi_region_detector_training.PhiRegionDetectorTrainingConfig,
    ) -> dict[str, object]:
        captured_configs.append(config)
        output_dir.mkdir(parents=True, exist_ok=True)
        for artifact_name in ("phi.onnx", "best.pt", "phi.json"):
            (output_dir / artifact_name).write_bytes(b"training-artifact")
        return {
            "model_path": str(output_dir / "phi.onnx"),
            "checkpoint_path": str(output_dir / "best.pt"),
            "onnx_path": str(output_dir / "phi.onnx"),
            "meta_path": str(output_dir / "phi.json"),
        }

    monkeypatch.setattr(
        phi_region_detector_training,
        "train_phi_region_detector",
        fake_train_phi_region_detector,
    )

    # Act
    with override_settings(MODEL_TRAINING_STAGING_ROOT=tmp_path / "staging"):
        model_training_jobs._execute_model_training_run(
            run.run_key,
            command_kwargs={"_command_name": "invalid_broker_override"},
        )

    # Assert
    run.refresh_from_db()
    model_training_jobs._execute_model_training_run(run.run_key)
    assert len(captured_configs) == 1
    assert captured_configs[0].output_dir.parent == output_dir
    assert captured_configs[0].dataset_yaml == dataset_yaml.resolve()
    assert captured_configs[0].run_name == "worker-aaa"
    assert run.status == AIModelTrainingRun.STATUS_COMPLETED
    assert run.error == ""
    assert run.result["model_path"] == str(output_dir / "phi.onnx")
    assert run.artifact_paths == {
        "model_path": str(output_dir / "phi.onnx"),
        "checkpoint_path": str(output_dir / "best.pt"),
        "onnx_path": str(output_dir / "phi.onnx"),
        "meta_path": str(output_dir / "phi.json"),
    }
    assert '"reason": "not_image_multilabel"' in run.stdout


@pytest.mark.django_db
def test_live_model_training_claim_cannot_be_taken_twice() -> None:
    # Arrange
    run = _phi_training_run({"_command_name": "train_phi_region_detector"})

    # Act
    first_fence = model_training_jobs._claim_model_training_run(run.run_id)
    second_fence = model_training_jobs._claim_model_training_run(run.run_id)

    # Assert
    assert first_fence is not None
    assert second_fence is None
    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_RUNNING
    assert run.fencing_token == first_fence.fencing_token


@pytest.mark.django_db(transaction=True)
def test_stale_model_training_completion_is_rejected(
    training_snapshot: Path, monkeypatch: MonkeyPatch
) -> None:
    def unlocked_path() -> Path:
        assert not transaction.get_connection().in_atomic_block
        return training_snapshot.with_name("events.json")

    monkeypatch.setattr(training_metrics, "_path", unlocked_path)
    # Arrange
    run = _phi_training_run({"_command_name": "train_phi_region_detector"})
    stale_fence = model_training_jobs._claim_model_training_run(run.run_id)
    assert stale_fence is not None
    AIModelTrainingRun.objects.filter(pk=run.pk).update(
        attempt_id=uuid.uuid4(),
        owner_id="replacement-worker",
        fencing_token=stale_fence.fencing_token + 1,
    )

    # Act / Assert
    with pytest.raises(RuntimeError, match="ownership fence"):
        model_training_jobs._finish_model_training_run(
            stale_fence,
            status=AIModelTrainingRun.STATUS_COMPLETED,
            result={"model_path": "/replacement/model.onnx"},
            artifact_paths={"model_path": "/replacement/model.onnx"},
        )

    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_RUNNING
    assert run.owner_id == "replacement-worker"
    training_metrics.export(training_snapshot)
    assert (
        "endoreg_training_stale_publications_rejected_total 1"
        in training_snapshot.read_text()
    )
    assert "endoreg_training_jobs_running 1" in training_snapshot.read_text()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "target_status",
    [AIModelTrainingRun.STATUS_COMPLETED, AIModelTrainingRun.STATUS_FAILED],
)
def test_expired_model_training_lease_rejects_completion(
    target_status: str,
) -> None:
    # Arrange
    run = _phi_training_run({"_command_name": "train_phi_region_detector"})
    fence = model_training_jobs._claim_model_training_run(run.run_id)
    assert fence is not None
    expired_at = timezone.now() - timedelta(minutes=1)
    AIModelTrainingRun.objects.filter(pk=run.pk).update(
        heartbeat_at=expired_at,
        lease_expires_at=expired_at,
    )

    # Act / Assert
    with pytest.raises(RuntimeError, match="ownership fence"):
        model_training_jobs._finish_model_training_run(
            fence,
            status=target_status,
            error="worker result after lease expiry",
        )

    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_RUNNING
    assert run.attempt_id == fence.attempt_id
    assert run.fencing_token == fence.fencing_token


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("exhausted", [False, True])
def test_model_training_dispatch_failure_respects_retry_budget(
    monkeypatch: MonkeyPatch, exhausted: bool
) -> None:
    # Arrange
    from endoreg_db import tasks

    run = _phi_training_run({"_command_name": "train_phi_region_detector"})
    if exhausted:
        run.retry_count = run.max_retries
        run.save(update_fields=["retry_count"])

    def accept_secure_transport(_kind: object) -> None:
        return None

    monkeypatch.setattr(
        model_training_jobs,
        "ensure_secure_transport_for_job_kind",
        accept_secure_transport,
    )

    def fail_dispatch(*args: object, **kwargs: object) -> None:
        raise ConnectionError("training broker unavailable")

    monkeypatch.setattr(tasks.run_model_training_task, "apply_async", fail_dispatch)

    # Act
    with (
        override_settings(MODEL_TRAINING_JOB_MODE="celery"),
        pytest.raises(ConnectionError, match="broker unavailable"),
    ):
        model_training_jobs._launch_model_training_run(
            run.run_key,
            command_kwargs=cast(dict[str, object], run.command_kwargs),
        )

    # Assert
    run.refresh_from_db()
    if exhausted:
        assert run.status == AIModelTrainingRun.STATUS_FAILED
        assert run.retry_count == run.max_retries
        assert run.next_retry_at is None
        assert run.finished_at is not None
    else:
        assert run.status == AIModelTrainingRun.STATUS_RETRY_WAIT
        assert run.retry_count == 1
        assert run.next_retry_at is not None
        assert run.finished_at is None
    assert run.dispatch_error == "training broker unavailable"
    assert model_training_jobs._claim_model_training_run(run.run_id) is None


@pytest.mark.django_db(transaction=True)
@override_settings(MODEL_TRAINING_JOB_MODE="celery")
def test_training_dispatch_requires_commit(monkeypatch: MonkeyPatch) -> None:
    from unittest.mock import Mock

    from endoreg_db import tasks

    publish = Mock()
    monkeypatch.setattr(tasks.run_model_training_task, "apply_async", publish)
    monkeypatch.setattr(
        model_training_jobs, "ensure_secure_transport_for_job_kind", Mock()
    )
    run = _phi_training_run({"_command_name": "train_phi_region_detector"})
    for rollback in (True, False):
        with transaction.atomic():
            model_training_jobs._launch_model_training_run(
                run.run_key, command_kwargs={}
            )
            publish.assert_not_called()
            transaction.set_rollback(rollback)
    publish.assert_called_once()
    assert publish.call_args.kwargs["args"] == (run.run_key,)


@pytest.mark.django_db
def test_model_training_cannot_complete_with_missing_artifacts(
    training_snapshot: Path,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    # Arrange
    from lx_anonymizer.text_detection import phi_region_detector_training

    dataset_yaml = tmp_path / "dataset.yml"
    dataset_yaml.write_text("path: .\ntrain: train\nval: val\n", encoding="utf-8")
    output_dir = tmp_path / "missing-output"
    command_kwargs = _phi_training_command_kwargs(dataset_yaml, output_dir)
    run = _phi_training_run(command_kwargs)

    def return_missing_artifacts(
        _config: phi_region_detector_training.PhiRegionDetectorTrainingConfig,
    ) -> dict[str, object]:
        return {
            "model_path": str(output_dir / "missing.onnx"),
            "checkpoint_path": str(output_dir / "missing.pt"),
            "onnx_path": str(output_dir / "missing.onnx"),
            "meta_path": str(output_dir / "missing.json"),
        }

    monkeypatch.setattr(
        phi_region_detector_training,
        "train_phi_region_detector",
        return_missing_artifacts,
    )

    # Act
    with override_settings(MODEL_TRAINING_STAGING_ROOT=tmp_path / "staging"):
        model_training_jobs._execute_model_training_run(
            run.run_key,
            command_kwargs=command_kwargs,
        )

    # Assert
    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_FAILED
    assert run.result is None
    assert run.artifact_paths == {}
    assert "artifact" in run.error.lower()
    training_metrics.export(training_snapshot)
    assert (
        "endoreg_training_artifact_verification_failures_total 1"
        in training_snapshot.read_text()
    )


@pytest.mark.django_db
def test_phi_retraining_worker_marks_lx_anonymizer_failure_failed(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    # Arrange
    from lx_anonymizer.text_detection import phi_region_detector_training

    dataset_yaml = tmp_path / "dataset.yml"
    dataset_yaml.write_text(
        "path: .\ntrain: images/train\nval: images/val\n", encoding="utf-8"
    )
    command_kwargs = _phi_training_command_kwargs(dataset_yaml, tmp_path / "runs")
    run = _phi_training_run(command_kwargs)

    def fail_training(
        config: phi_region_detector_training.PhiRegionDetectorTrainingConfig,
    ) -> dict[str, object]:
        raise RuntimeError("lx-anonymizer training failed")

    monkeypatch.setattr(
        phi_region_detector_training,
        "train_phi_region_detector",
        fail_training,
    )

    # Act
    with override_settings(MODEL_TRAINING_STAGING_ROOT=tmp_path / "staging"):
        model_training_jobs._execute_model_training_run(
            run.run_key,
            command_kwargs=command_kwargs,
        )

    # Assert
    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_FAILED
    assert run.error == "lx-anonymizer training failed"
    assert "RuntimeError: lx-anonymizer training failed" in run.stdout
    assert run.result is None
    assert run.artifact_paths == {}


@pytest.mark.django_db
def test_prepare_model_training_inputs_streams_missing_frames_from_processed_video(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    center = Center.objects.create(
        name=f"training-center-{uuid.uuid4().hex[:8]}",
        display_name="Training Center",
    )
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"training-video-{uuid.uuid4().hex}",
        frame_dir=str(tmp_path / "frames"),
        processed_file="anonymized_videos/processed.mp4",
    )
    video.state = create_media_state(
        VideoState,
        sensitive_meta_processed=True,
        anonymized=True,
        anonymization_validated=True,
        outside_segments_removed=True,
        segment_annotations_validated=True,
        ready_for_export_at=timezone.now(),
        ready_for_export_by="test-reviewer",
        processed_file_sha256="a" * 64,
        ready_for_export=True,
    )
    video.save(update_fields=["state"])
    frame = Frame.objects.create(
        video=video,
        frame_number=7,
        relative_path="frame_0000007.jpg",
        is_extracted=False,
    )
    label = Label.objects.create(name=f"training-label-{uuid.uuid4().hex[:8]}")
    annotation = ImageClassificationAnnotation.objects.create(
        information_source=InformationSource.objects.get_or_create(
            name="manual_annotation"
        )[0],
        frame=frame,
        label=label,
        value=True,
    )
    dataset = AIDataSet.objects.create(
        name=f"training-dataset-{uuid.uuid4().hex[:8]}",
        dataset_type=AIDataSet.DATASET_TYPE_IMAGE,
        ai_model_type=AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL,
    )
    dataset.image_annotations.add(annotation)

    calls: list[dict[str, object]] = []

    def fake_extract_frame_range_to_directory(
        video_arg: VideoFile, **kwargs: object
    ) -> list[Path]:
        calls.append(dict(kwargs))
        calls[-1]["video"] = video_arg
        output_dir = cast(Path, kwargs["output_dir"])
        (output_dir / "frame_0000007.jpg").write_bytes(b"frame")
        return [output_dir / "frame_0000007.jpg"]

    monkeypatch.setattr(
        model_training_jobs,
        "extract_frame_range_to_directory",
        fake_extract_frame_range_to_directory,
        raising=False,
    )

    result = model_training_jobs.prepare_model_training_inputs(
        {"dataset_id": dataset.pk}
    )

    frame.refresh_from_db()
    assert result["prepared"] is True
    assert result["annotation_source_scope"] == "all"
    assert result["frame_count"] == 1
    assert frame.is_extracted is False
    assert not frame.file_path.exists()
    assert calls == []


@pytest.mark.django_db
def test_prepare_model_training_inputs_rejects_unready_processed_video(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    center = Center.objects.create(
        name=f"training-unready-center-{uuid.uuid4().hex[:8]}",
        display_name="Training Unready Center",
    )
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"training-unready-video-{uuid.uuid4().hex}",
        frame_dir=str(tmp_path / "frames"),
        processed_file="anonymized_videos/processed.mp4",
    )
    frame = Frame.objects.create(
        video=video,
        frame_number=3,
        relative_path="frame_0000003.jpg",
        is_extracted=False,
    )
    label = Label.objects.create(name=f"training-unready-label-{uuid.uuid4().hex[:8]}")
    annotation = ImageClassificationAnnotation.objects.create(
        information_source=InformationSource.objects.get_or_create(
            name="manual_annotation"
        )[0],
        frame=frame,
        label=label,
        value=True,
    )
    dataset = AIDataSet.objects.create(
        name=f"training-unready-dataset-{uuid.uuid4().hex[:8]}",
        dataset_type=AIDataSet.DATASET_TYPE_IMAGE,
        ai_model_type=AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL,
    )
    dataset.image_annotations.add(annotation)

    def fail_extract_frame_range_to_directory(**kwargs: object) -> None:
        raise AssertionError("unready videos must not be extracted")

    monkeypatch.setattr(
        model_training_jobs,
        "extract_frame_range_to_directory",
        fail_extract_frame_range_to_directory,
        raising=False,
    )

    with pytest.raises(ValueError, match="validated, export-ready"):
        model_training_jobs.prepare_model_training_inputs({"dataset_id": dataset.pk})


@pytest.mark.django_db
def test_prepare_model_training_inputs_streams_dataset_video_annotation_frames(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    center = Center.objects.create(
        name=f"training-segment-center-{uuid.uuid4().hex[:8]}",
        display_name="Training Segment Center",
    )
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"training-segment-video-{uuid.uuid4().hex}",
        frame_dir=str(tmp_path / "frames"),
        processed_file="anonymized_videos/processed.mp4",
    )
    frame = Frame.objects.create(
        video=video,
        frame_number=7,
        relative_path="frame_0000007.jpg",
        is_extracted=False,
    )
    label = Label.objects.create(name=f"training-segment-label-{uuid.uuid4().hex[:8]}")
    segment = LabelVideoSegment.objects.create(
        source=InformationSource.objects.get_or_create(name="manual_annotation")[0],
        video_file=video,
        label=label,
        start_frame_number=7,
        end_frame_number=8,
    )
    dataset = AIDataSet.objects.create(
        name=f"training-segment-dataset-{uuid.uuid4().hex[:8]}",
        dataset_type=AIDataSet.DATASET_TYPE_IMAGE,
        ai_model_type=AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL,
    )
    dataset.video_annotations.add(segment)

    video.state = create_media_state(
        VideoState,
        sensitive_meta_processed=True,
        anonymized=True,
        anonymization_validated=True,
        outside_segments_removed=True,
        segment_annotations_validated=True,
        ready_for_export_at=timezone.now(),
        ready_for_export_by="test-reviewer",
        processed_file_sha256="a" * 64,
        ready_for_export=True,
    )
    video.save(update_fields=["state"])

    calls: list[dict[str, object]] = []

    def fake_extract_frame_range_to_directory(
        video_arg: VideoFile, **kwargs: object
    ) -> list[Path]:
        calls.append(dict(kwargs))
        calls[-1]["video"] = video_arg
        output_dir = cast(Path, kwargs["output_dir"])
        (output_dir / "frame_0000007.jpg").write_bytes(b"frame")
        return [output_dir / "frame_0000007.jpg"]

    monkeypatch.setattr(
        model_training_jobs,
        "extract_frame_range_to_directory",
        fake_extract_frame_range_to_directory,
        raising=False,
    )

    result = model_training_jobs.prepare_model_training_inputs(
        {"dataset_id": dataset.pk}
    )

    frame.refresh_from_db()
    assert result["prepared"] is True
    assert result["annotation_source_scope"] == "all"
    assert result["frame_count"] == 1
    assert frame.is_extracted is False
    assert not frame.file_path.exists()
    assert calls == []


@pytest.mark.django_db
def test_prepare_model_training_inputs_skips_segments_for_frame_only_scope(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    center = Center.objects.create(
        name=f"training-frame-only-center-{uuid.uuid4().hex[:8]}",
        display_name="Training Frame Only Center",
    )
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"training-frame-only-video-{uuid.uuid4().hex}",
        frame_dir=str(tmp_path / "frames"),
        processed_file="anonymized_videos/processed.mp4",
    )
    frame = Frame.objects.create(
        video=video,
        frame_number=7,
        relative_path="frame_0000007.jpg",
        is_extracted=False,
    )
    label = Label.objects.create(
        name=f"training-frame-only-label-{uuid.uuid4().hex[:8]}"
    )
    segment = LabelVideoSegment.objects.create(
        source=InformationSource.objects.get_or_create(name="manual_annotation")[0],
        video_file=video,
        label=label,
        start_frame_number=7,
        end_frame_number=8,
    )
    dataset = AIDataSet.objects.create(
        name=f"training-frame-only-dataset-{uuid.uuid4().hex[:8]}",
        dataset_type=AIDataSet.DATASET_TYPE_IMAGE,
        ai_model_type=AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL,
    )
    dataset.video_annotations.add(segment)

    def fail_extract_frame_range_to_directory(*args: object, **kwargs: object) -> None:
        raise AssertionError("frame_only scope must not materialize segment frames")

    monkeypatch.setattr(
        model_training_jobs,
        "extract_frame_range_to_directory",
        fail_extract_frame_range_to_directory,
        raising=False,
    )

    result = model_training_jobs.prepare_model_training_inputs(
        {"dataset_id": dataset.pk, "annotation_source_scope": "frame_only"}
    )

    frame.refresh_from_db()
    assert result["prepared"] is True
    assert result["annotation_source_scope"] == "frame_only"
    assert result["frame_count"] == 0
    assert frame.is_extracted is False


@pytest.mark.django_db
def test_prepare_model_training_inputs_skips_frame_annotations_for_segment_only_scope(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    center = Center.objects.create(
        name=f"training-segment-only-center-{uuid.uuid4().hex[:8]}",
        display_name="Training Segment Only Center",
    )
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"training-segment-only-video-{uuid.uuid4().hex}",
        frame_dir=str(tmp_path / "frames"),
        processed_file="anonymized_videos/processed.mp4",
    )
    frame = Frame.objects.create(
        video=video,
        frame_number=11,
        relative_path="frame_0000011.jpg",
        is_extracted=False,
    )
    label = Label.objects.create(
        name=f"training-segment-only-label-{uuid.uuid4().hex[:8]}"
    )
    annotation = ImageClassificationAnnotation.objects.create(
        information_source=InformationSource.objects.get_or_create(
            name="manual_annotation"
        )[0],
        frame=frame,
        label=label,
        value=True,
    )
    dataset = AIDataSet.objects.create(
        name=f"training-segment-only-dataset-{uuid.uuid4().hex[:8]}",
        dataset_type=AIDataSet.DATASET_TYPE_IMAGE,
        ai_model_type=AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL,
    )
    dataset.image_annotations.add(annotation)

    def fail_extract_frame_range_to_directory(*args: object, **kwargs: object) -> None:
        raise AssertionError(
            "segment_only scope must not materialize frame annotations"
        )

    monkeypatch.setattr(
        model_training_jobs,
        "extract_frame_range_to_directory",
        fail_extract_frame_range_to_directory,
        raising=False,
    )

    result = model_training_jobs.prepare_model_training_inputs(
        {"dataset_id": dataset.pk, "annotation_source_scope": "segment_only"}
    )

    frame.refresh_from_db()
    assert result["prepared"] is True
    assert result["annotation_source_scope"] == "segment_only"
    assert result["frame_count"] == 0
    assert frame.is_extracted is False


@pytest.mark.django_db
def test_prepare_model_training_inputs_only_selects_sparse_segment_frames(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    center = Center.objects.create(
        name=f"training-sparse-segment-center-{uuid.uuid4().hex[:8]}",
        display_name="Training Sparse Segment Center",
    )
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"training-sparse-segment-video-{uuid.uuid4().hex}",
        frame_dir=str(tmp_path / "frames"),
        processed_file="anonymized_videos/processed.mp4",
    )
    label = Label.objects.create(
        name=f"training-sparse-segment-label-{uuid.uuid4().hex[:8]}"
    )
    dataset = AIDataSet.objects.create(
        name=f"training-sparse-segment-dataset-{uuid.uuid4().hex[:8]}",
        dataset_type=AIDataSet.DATASET_TYPE_IMAGE,
        ai_model_type=AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL,
    )

    segment_frames: list[Frame] = []
    for index in range(121):
        frame_number = index * 2
        segment_frames.append(
            Frame.objects.create(
                video=video,
                frame_number=frame_number,
                relative_path=f"frame_{frame_number:07d}.jpg",
                is_extracted=False,
            )
        )
        segment = LabelVideoSegment.objects.create(
            source=InformationSource.objects.get_or_create(name="manual_annotation")[0],
            video_file=video,
            label=label,
            start_frame_number=frame_number,
            end_frame_number=frame_number + 1,
        )
        dataset.video_annotations.add(segment)

    non_segment_frame = Frame.objects.create(
        video=video,
        frame_number=1,
        relative_path="frame_0000001.jpg",
        is_extracted=False,
    )
    video.state = create_media_state(
        VideoState,
        sensitive_meta_processed=True,
        anonymized=True,
        anonymization_validated=True,
        outside_segments_removed=True,
        segment_annotations_validated=True,
        ready_for_export_at=timezone.now(),
        ready_for_export_by="test-reviewer",
        processed_file_sha256="a" * 64,
        ready_for_export=True,
    )
    video.save(update_fields=["state"])

    calls: list[dict[str, object]] = []

    def fake_extract_frame_range_to_directory(
        video_arg: VideoFile, **kwargs: object
    ) -> list[Path]:
        calls.append({**kwargs, "video": video_arg})
        output_dir = cast(Path, kwargs["output_dir"])
        start_frame = cast(int, kwargs["start_frame"])
        end_frame = cast(int, kwargs["end_frame"])
        for frame_number in range(start_frame, end_frame):
            (output_dir / f"frame_{frame_number:07d}.jpg").write_bytes(b"frame")
        return []

    monkeypatch.setattr(
        model_training_jobs,
        "extract_frame_range_to_directory",
        fake_extract_frame_range_to_directory,
        raising=False,
    )

    result = model_training_jobs.prepare_model_training_inputs(
        {"dataset_id": dataset.pk, "annotation_source_scope": "segment_only"}
    )

    non_segment_frame.refresh_from_db()
    assert result["prepared"] is True
    assert result["annotation_source_scope"] == "segment_only"
    assert result["frame_count"] == len(segment_frames)
    assert non_segment_frame.is_extracted is False
    assert not non_segment_frame.file_path.exists()
    assert calls == []


TRAINING_STATUSES = dict(AIModelTrainingRun.STATUS_CHOICES).keys()
TRAINING_STATUS_INPUTS = (*TRAINING_STATUSES, "", "unknown")


@pytest.mark.no_db
@pytest.mark.parametrize("current_status", TRAINING_STATUS_INPUTS)
@pytest.mark.parametrize("target_status", TRAINING_STATUS_INPUTS)
def test_training_transition_contract_is_exhaustive(
    current_status: str, target_status: str
) -> None:
    allowed = {
        "queued": {"queued", "running", "retry_wait", "failed", "lost"},
        "running": {"completed", "failed", "lost"},
        "retry_wait": {"retry_wait", "queued", "running", "failed"},
        "completed": {"lost"},
        "failed": {"failed"},
        "lost": {"lost", "retry_wait"},
    }
    assert allowed.keys() == TRAINING_STATUSES
    if target_status in allowed.get(current_status, set()):
        model_training_jobs._validate_model_training_status_transition(
            current_status=current_status, target_status=target_status
        )
    else:
        if current_status not in allowed or target_status not in allowed:
            message = "unknown model-training status"
        elif current_status == target_status:
            message = "non-idempotent model-training status transition"
        else:
            message = "invalid model-training status transition"
        with pytest.raises(ValueError, match=message):
            model_training_jobs._validate_model_training_status_transition(
                current_status=current_status, target_status=target_status
            )


@pytest.fixture
def training_snapshot(tmp_path: Path, monkeypatch: MonkeyPatch) -> Path:
    monkeypatch.setenv("ENDOREG_TRAINING_METRICS", "1")
    monkeypatch.setattr(training_metrics, "_path", lambda: tmp_path / "events.json")
    return tmp_path / "endoreg.prom"


@pytest.mark.django_db(transaction=True)
def test_training_metrics_commit_and_recovery(training_snapshot: Path) -> None:
    from endoreg_db.tasks import retry_due_model_training_runs_task

    run = _phi_training_run({"_command_name": "train_phi_region_detector"})
    with transaction.atomic():
        model_training_jobs._schedule_model_training_dispatch_retry(
            run.run_id, error="private"
        )
        transaction.set_rollback(True)
    training_metrics.export(training_snapshot)
    initial = training_snapshot.read_text()
    assert "endoreg_training_job_retries_total 0" in initial
    assert "recovery_duration" not in initial
    model_training_jobs._schedule_model_training_dispatch_retry(
        run.run_id, error="private"
    )
    retry_due_model_training_runs_task.run()
    training_metrics.export(training_snapshot)
    snapshot = training_snapshot.read_text()
    assert "endoreg_training_job_retries_total 1" in snapshot
    assert "endoreg_training_jobs_pending 1" in snapshot
    assert "endoreg_training_recovery_duration_seconds " in snapshot
    assert "private" not in snapshot
    training_snapshot.with_name("events.json").write_text("{}")
    training_metrics.record("failure")
    with pytest.raises(ValueError):
        training_metrics.export(training_snapshot)
    assert training_snapshot.read_text() == snapshot


@pytest.mark.no_db
def test_training_events_survive_brief_lock_contention(training_snapshot: Path) -> None:
    state = training_snapshot.with_name("events.json")
    with ThreadPoolExecutor(max_workers=1) as worker:
        with advisory_file_lock(lock_path=state.with_suffix(".lock")):
            pending = worker.submit(training_metrics.record, "stale")
            with pytest.raises(TimeoutError):
                pending.result(timeout=0.5)
            assert not state.exists()
        pending.result(timeout=5)
    assert json.loads(state.read_bytes())["stale"] == 1


@pytest.mark.no_db
def test_training_events_timeout_preserves_counters(
    training_snapshot: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state = training_snapshot.with_name("events.json")
    training_metrics.record("retry")
    previous = state.read_bytes()
    with ThreadPoolExecutor(max_workers=1) as worker:
        with advisory_file_lock(lock_path=state.with_suffix(".lock")):
            worker.submit(training_metrics.record, "failure").result(timeout=5)
    assert "Training telemetry update timed out" in caplog.text
    assert state.read_bytes() == previous


@pytest.mark.no_db
def test_training_events_are_opt_in_and_serialized(
    training_snapshot: Path, monkeypatch: MonkeyPatch
) -> None:
    state = training_snapshot.with_name("events.json")
    monkeypatch.delenv("ENDOREG_TRAINING_METRICS")
    training_metrics.record("retry")
    assert not state.exists()
    with pytest.raises(ValueError, match="disabled"):
        training_metrics.export(training_snapshot)

    monkeypatch.setenv("ENDOREG_TRAINING_METRICS", "1")
    with ThreadPoolExecutor(max_workers=4) as workers:
        futures = [workers.submit(training_metrics.record, "retry") for _ in range(20)]
        for future in futures:
            future.result()

    assert json.loads(state.read_bytes())["retries"] == 20
    assert state.stat().st_mode & 0o777 == 0o600


@pytest.mark.django_db
def test_missing_training_manifest_stays_lost() -> None:
    run = _phi_training_run({})
    run.status = AIModelTrainingRun.STATUS_COMPLETED
    run.save()
    assert model_training_jobs.reconcile_model_training_artifacts() == 1
    model_training_jobs._mark_lost_model_training_runs()
    run.refresh_from_db()
    assert run.status == AIModelTrainingRun.STATUS_LOST
    assert run.retry_count == 0


@pytest.mark.django_db
def test_reconcile_training_artifacts_rotates_and_rechecks_hashes(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    with override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": str(tmp_path),
            }
        }
    ):
        legacy = _phi_training_run({})
        current = _phi_training_run({})
        model = tmp_path / "model.onnx"
        model.write_bytes(b"good")
        paths = {"model_path": str(model)}
        result = {
            **paths,
            "training_result": {
                "status": "success",
                "artifacts": [
                    {
                        "kind": "model",
                        "path": str(model),
                        "bytes": 4,
                        "checksum_sha256": model_training_jobs.get_file_hash(model),
                    }
                ],
            },
        }
        for run in (legacy, current):
            run.status = AIModelTrainingRun.STATUS_COMPLETED
            run.artifact_paths = paths
            run.result = result if run == current else paths
            run.save()

        reconcile = model_training_jobs.reconcile_model_training_artifacts

        def unavailable(path: Path) -> str:
            raise RuntimeError("hash backend unavailable")

        with monkeypatch.context() as context:
            context.setattr(model_training_jobs, "get_file_hash", unavailable)
            with pytest.raises(RuntimeError, match="hash backend unavailable"):
                reconcile(limit=2)
        current.refresh_from_db()
        assert current.status == AIModelTrainingRun.STATUS_COMPLETED
        assert reconcile(limit=1) == 0  # End of sweep after verifier failure.

        model.write_bytes(b"oops")
        assert reconcile(limit=1) == 0
        assert reconcile(limit=1) == 1
        current.refresh_from_db()
        assert current.status == AIModelTrainingRun.STATUS_LOST
        legacy.refresh_from_db()
        assert legacy.status == AIModelTrainingRun.STATUS_COMPLETED
        model.write_bytes(b"")
        assert reconcile(limit=1) == 1
        assert reconcile(limit=1) == 0

        model_training_jobs._mark_lost_model_training_runs()
        for run in (legacy, current):
            run.refresh_from_db()
            assert run.status == AIModelTrainingRun.STATUS_LOST
            assert run.retry_count == 0
            assert run.next_retry_at is None
            assert run.artifact_paths == paths
            assert run.result == (result if run == current else paths)
