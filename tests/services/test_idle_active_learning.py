"""Idle-time active learning: native gate, segment plan evidence and run queueing."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from unittest import mock

import pytest
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from tests.helpers.media_states import create_media_state

from endoreg_db.models import (
    AIDataSet,
    AIModelTrainingRun,
    Center,
    Frame,
    InformationSource,
    Label,
    LabelVideoSegment,
    LabelVideoSegmentState,
    VideoFile,
    VideoState,
)
from endoreg_db.schemas import validate_ai_model_training_request_payload
from endoreg_db.services.datasets.training_selection import (
    training_annotation_querysets,
)
from endoreg_db.services.jobs import idle_active_learning as idle
from endoreg_db.services.jobs.model_training_jobs import _model_training_run_payload
from endoreg_db.services.jobs.idle_active_learning import (
    DatasetObservation,
    IdleActiveLearningSettings,
    IdleRetrainingDecision,
    SystemSignals,
)


IDLE_SYSTEM = SystemSignals(
    busy_queue_jobs=0,
    quiet_seconds=3600,
    gpu_utilization_percent=2.0,
    gpu_free_memory_fraction=0.9,
)


def _settings(dataset_id: int, **overrides: object) -> IdleActiveLearningSettings:
    payload: dict[str, object] = {
        "enabled": True,
        "dataset_ids": [dataset_id],
        "training": {"backbone_name": "gastro_rn50", "labelset_version": 1},
        "min_new_reviewed_segments": 1,
        "plan": {"budget": 6, "boundary_margin_frames": 5},
    }
    payload.update(overrides)
    return IdleActiveLearningSettings.model_validate(payload)


class DecisionMirrorTests(TestCase):
    """Python only forwards observations; the native reducer decides."""

    def _decide(
        self,
        system: SystemSignals,
        *,
        open_training_runs: int = 0,
        previous_reviewed_segment_count: int | None = None,
        last_run_epoch: float | None = None,
    ) -> IdleRetrainingDecision:
        observation = DatasetObservation(
            open_training_runs=open_training_runs,
            reviewed_segment_count=5,
            previous_reviewed_segment_count=previous_reviewed_segment_count,
            last_run_epoch=last_run_epoch,
        )
        return idle.decide(
            system, observation, _settings(1), runs_queued_this_tick=0, now_epoch=1e9
        )

    def test_native_tokens_map_onto_the_python_mirror(self) -> None:
        unknown = SystemSignals(None, 0, None, None)
        assert self._decide(IDLE_SYSTEM) is IdleRetrainingDecision.RUN
        assert self._decide(unknown) is IdleRetrainingDecision.QUEUE_STATE_UNKNOWN
        assert (
            self._decide(IDLE_SYSTEM, open_training_runs=1)
            is IdleRetrainingDecision.TRAINING_IN_PROGRESS
        )
        assert (
            self._decide(IDLE_SYSTEM, previous_reviewed_segment_count=5)
            is IdleRetrainingDecision.INSUFFICIENT_NEW_LABELS
        )
        assert (
            self._decide(IDLE_SYSTEM, last_run_epoch=1e9 - 60)
            is IdleRetrainingDecision.COOLDOWN
        )

    def test_quiet_window_is_tracked_through_the_native_observer(self) -> None:
        cache.delete(idle.LAST_BUSY_CACHE_KEY)
        config = _settings(1)
        with (
            mock.patch.object(idle, "collect_gpu_state", return_value=(1.0, 0.9)),
            mock.patch.object(idle, "collect_busy_queue_jobs", side_effect=[0, 0, 2]),
        ):
            first = idle.collect_system_signals(config, now_epoch=1000.0)
            second = idle.collect_system_signals(config, now_epoch=1600.0)
            busy = idle.collect_system_signals(config, now_epoch=1700.0)
        assert first.quiet_seconds == 0  # no history counts as just busy
        assert second.quiet_seconds == 600
        assert busy.quiet_seconds == 0
        assert cache.get(idle.LAST_BUSY_CACHE_KEY) == 1700.0

    def test_only_heavy_queue_tasks_count(self) -> None:
        inspector = mock.Mock()
        inspector.active.return_value = {
            "w1": [{"delivery_info": {"routing_key": "inference"}}],
        }
        inspector.reserved.return_value = {
            "w1": [{"delivery_info": {"routing_key": "maintenance"}}, {}],
        }
        with mock.patch("celery.current_app.control.inspect", return_value=inspector):
            assert idle.collect_busy_queue_jobs() == 1
        inspector.reserved.return_value = None
        with mock.patch("celery.current_app.control.inspect", return_value=inspector):
            assert idle.collect_busy_queue_jobs() is None

    def test_idle_training_requires_reviewed_labels(self) -> None:
        with pytest.raises(ValueError, match="treat_unlabeled_as_negative"):
            _settings(
                1,
                training={
                    "backbone_name": "gastro_rn50",
                    "labelset_version": 1,
                    "treat_unlabeled_as_negative": True,
                },
            )
        with pytest.raises(ValueError, match="min_new_reviewed_segments"):
            _settings(1, min_new_reviewed_segments=0)

    def test_disabled_by_default_and_enabled_requires_training_template(self) -> None:
        assert idle.load_idle_active_learning_settings().enabled is False
        with self.settings(
            ENDOREG_IDLE_ACTIVE_LEARNING={"enabled": True, "dataset_ids": [1]}
        ):
            with pytest.raises(ValueError, match="training"):
                idle.load_idle_active_learning_settings()


class IdleTickIntegrationTests(TestCase):
    def setUp(self) -> None:
        self.label = Label.objects.create(name="idle-polyp")
        self.video = VideoFile.objects.create(
            center=Center.objects.create(name="idle-center"),
            raw_video_hash="idle-video",
            original_file_name="idle.mp4",
            processed_file="anonymized_videos/idle.mp4",
            fps=25.0,
            frame_count=400,
        )
        for number in range(0, 400, 2):
            Frame.objects.create(
                video=self.video,
                frame_number=number,
                timestamp=number / 25.0,
                relative_path=f"frame_{number:07d}.jpg",
            )
        self.dataset = AIDataSet.objects.create(
            name="idle-dataset",
            dataset_type=AIDataSet.DATASET_TYPE_IMAGE,
            ai_model_type=AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL,
        )
        # One broad and one short reviewed segment.
        for start, end in ((0, 300), (320, 330)):
            segment = LabelVideoSegment.objects.create(
                video_file=self.video,
                label=self.label,
                start_frame_number=start,
                end_frame_number=end,
            )
            segment.mark_validated()
            self.dataset.video_annotations.add(segment)

        self.video.state = create_media_state(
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
        self.video.save(update_fields=["state"])

    def test_unapproved_video_cannot_trigger_training(self) -> None:
        VideoFile.objects.filter(pk=self.video.pk).update(processed_file="")
        results = idle.run_idle_active_learning_tick(
            config=_settings(self.dataset.pk), system=IDLE_SYSTEM
        )
        assert results[0].decision == IdleRetrainingDecision.INSUFFICIENT_NEW_LABELS
        assert not AIModelTrainingRun.objects.exists()

    def test_withdrawn_prediction_review_drops_below_training_threshold(self) -> None:
        config = _settings(self.dataset.pk, min_new_reviewed_segments=2)
        prediction, _ = InformationSource.objects.get_or_create(name="prediction")
        segment = self.dataset.video_annotations.get(start_frame_number=320)
        LabelVideoSegment.objects.filter(pk=segment.pk).update(source=prediction)
        # Isolate review withdrawal from changes to the video's export approval.
        _, segments = training_annotation_querysets(
            self.dataset, source_scope=config.require_training().annotation_source_scope
        )
        assert segments.count() == 2
        LabelVideoSegmentState.objects.filter(origin=segment).update(is_validated=False)
        assert segments.count() == 1
        (outcome,) = idle.run_idle_active_learning_tick(
            config=config, system=IDLE_SYSTEM
        )
        assert outcome.decision is IdleRetrainingDecision.INSUFFICIENT_NEW_LABELS
        assert not AIModelTrainingRun.objects.exists()

    def test_idle_tick_queues_one_run_with_published_plan_and_never_restacks(
        self,
    ) -> None:
        pytest.importorskip("lx_ai_core.segment_training")
        config = _settings(self.dataset.pk)
        with (
            mock.patch(
                "endoreg_db.services.jobs.model_training_jobs._launch_model_training_run"
            ) as launch,
            self.captureOnCommitCallbacks(execute=True),
        ):
            outcomes = idle.run_idle_active_learning_tick(
                config=config, system=IDLE_SYSTEM
            )

        assert [outcome.decision for outcome in outcomes] == [
            IdleRetrainingDecision.RUN
        ]
        run = AIModelTrainingRun.objects.get(dataset=self.dataset)
        assert run.treat_unlabeled_as_negative is False
        assert run.status == AIModelTrainingRun.STATUS_QUEUED
        launch.assert_called_once()
        provenance = validate_ai_model_training_request_payload(run.request_payload)[
            "idle_active_learning"
        ]
        assert _model_training_run_payload(run)["active_learning"] == {
            "reviewed_segment_count": 2,
            "planned_frame_count": 6,
            "candidate_frame_count": provenance["candidate_frame_count"],
        }
        plan_path = Path(provenance["plan_path"])
        assert stat.S_IMODE(plan_path.stat().st_mode) == 0o600
        plan = json.loads(plan_path.read_text())
        self.addCleanup(plan_path.unlink)
        assert provenance["planned_frame_count"] == len(plan["frames"]) == 6
        assert provenance["reviewed_segment_count"] == 2
        short_picks = [f for f in plan["frames"] if 320 <= f["frame_number"] < 330]
        assert short_picks, "short reviewed finding keeps a share of the budget"

        again = idle.run_idle_active_learning_tick(config=config, system=IDLE_SYSTEM)
        assert again[0].decision is IdleRetrainingDecision.TRAINING_IN_PROGRESS
        assert AIModelTrainingRun.objects.filter(dataset=self.dataset).count() == 1

    def test_unobservable_queues_block_the_tick(self) -> None:
        outcomes = idle.run_idle_active_learning_tick(
            config=_settings(self.dataset.pk),
            system=SystemSignals(None, 3600, 2.0, 0.9),
        )
        assert outcomes[0].decision is IdleRetrainingDecision.QUEUE_STATE_UNKNOWN
        assert not AIModelTrainingRun.objects.exists()
