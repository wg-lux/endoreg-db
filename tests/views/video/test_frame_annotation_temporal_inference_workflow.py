import json
from importlib import import_module

# pyright: reportUnknownMemberType=false, reportUnknownArgumentType=false
from typing import TypedDict, Unpack
from unittest.mock import patch

import lx_ai_core
import numpy as np
from django.test import TestCase
from rest_framework.test import APIRequestFactory

from endoreg_db.models import (
    AIDataSet,
    AiModel,
    Center,
    Frame,
    ImageClassificationAnnotation,
    InformationSource,
    Label,
    LabelSet,
    LabelVideoSegment,
    ModelMeta,
    VideoFile,
    VideoPredictionMeta,
)
from endoreg_db.services.annotations.segment_annotations import (
    ensure_prediction_segment_annotations,
)

temporal_jobs = import_module("endoreg_db.services.video_files.temporal_inference")
from lx_dtypes.models.contracts.video_temporal_inference import (
    TemporalInferenceDispatchResult,
)

from endoreg_db.services.video_files._ai import VideoFrameScoreResult
from endoreg_db.views.video.ai import (
    FrameAnnotationBulkUpsertView,
    FrameAnnotationRandomTaskView,
    prediction_model_list,
    rerun_prediction_segments,
)


class _TemporalPredictionKwargs(TypedDict):
    frame_source_mode: str


class FrameAnnotationTemporalInferenceWorkflowIntegrationTest(TestCase):
    def setUp(self) -> None:
        from tests.helpers.video_timeline import constant_rate_video_metadata

        self.factory = APIRequestFactory()
        self.random_task_view = FrameAnnotationRandomTaskView.as_view()
        self.bulk_upsert_view = FrameAnnotationBulkUpsertView.as_view()

        self.center = Center.objects.create(name="temporal-frame-center")
        self.video = VideoFile.objects.create(
            center=self.center,
            raw_video_hash="temporal-frame-video",
            original_file_name="temporal_frame_video.mp4",
            processed_file="temporal_frame_video.mp4",
            fps=25.0,
            frame_count=30,
            meta=constant_rate_video_metadata(fps_num=25, frame_count=30),
        )
        all_frames = Frame.objects.bulk_create(
            [
                Frame(
                    video=self.video,
                    frame_number=frame_number,
                    relative_path=f"frame_{frame_number:07d}.jpg",
                    presentation_timestamp=frame_number,
                    timestamp=frame_number / 25,
                    is_extracted=False,
                )
                for frame_number in range(30)
            ]
        )
        self.frames = all_frames[10:13]
        self.manual_source = InformationSource.objects.create(name="manual_annotation")
        self.predicted_label = Label.objects.create(name="temporal-polyp")
        self.other_label = Label.objects.create(name="temporal-outside")
        self.label_set = LabelSet.objects.create(
            name="temporal-frame-label-group",
            version=1,
        )
        self.label_set.labels.add(self.predicted_label, self.other_label)

        self.ai_model = AiModel.objects.create(name="temporal-frame-model")
        self.model_meta = ModelMeta.objects.create(
            name="temporal-frame-model-meta",
            version="1",
            model=self.ai_model,
            labelset=self.label_set,
        )
        self.ai_model.active_meta = self.model_meta
        self.ai_model.save(update_fields=["active_meta"])

        self.dataset = AIDataSet.objects.create(
            name="temporal-frame-dataset",
            dataset_type=AIDataSet.DATASET_TYPE_VIDEO,
            ai_model_type=AIDataSet.AI_MODEL_TYPE_VIDEO_SEGMENT_CLASSIFICATION,
        )

    def _predict_temporal_frame_scores(
        self,
        video_file: VideoFile,
        *,
        model_meta: ModelMeta,
        **kwargs: Unpack[_TemporalPredictionKwargs],
    ) -> VideoFrameScoreResult:
        self.assertEqual(video_file, self.video)
        self.assertEqual(model_meta.pk, self.model_meta.pk)
        self.assertEqual(kwargs["frame_source_mode"], "stream")
        return VideoFrameScoreResult(
            labels=[self.predicted_label.name, self.other_label.name],
            frame_scores=np.asarray(
                [
                    [0.95, 0.05],
                    [0.93, 0.05],
                    [0.91, 0.04],
                ],
                dtype=np.float64,
            ),
            device="cpu",
            frame_count=3,
            frame_numbers=[10, 11, 12],
            timestamps=[0.4, 0.44, 0.48],
        )

    def _run_temporal_inference_without_io(self) -> LabelVideoSegment:
        with (
            patch.object(temporal_jobs, "update_video_meta", return_value=None),
            patch.object(
                temporal_jobs,
                "predict_video",
                side_effect=self._predict_temporal_frame_scores,
            ),
            patch.object(
                temporal_jobs,
                "_run_lx_ai_core_temporal_inference",
                return_value=lx_ai_core.InferenceResult(
                    model_spec=lx_ai_core.ModelSpec(
                        name=self.model_meta.name,
                        version=str(self.model_meta.version),
                        modality=lx_ai_core.Modality.VIDEO,
                        task_kind=lx_ai_core.TaskKind.TEMPORAL_MULTILABEL_SEGMENTATION,
                        backend=lx_ai_core.BackendName.TORCH,
                        labels=[self.predicted_label.name],
                        parameters={"model_meta_id": self.model_meta.pk},
                    ),
                    backend=lx_ai_core.BackendName.TORCH,
                    device="cpu",
                    duration_ms=1.0,
                    provenance={"test": "temporal"},
                    temporal_segments=[
                        lx_ai_core.TemporalSegment(
                            label=self.predicted_label.name,
                            start_frame=0,
                            end_frame=2,
                            score=1.0,
                        )
                    ],
                ),
            ),
        ):
            success = temporal_jobs.run_video_temporal_inference(
                self.video.pk,
                model_meta_id=self.model_meta.pk,
                delete_frames_after=False,
                frame_source_mode="stream",
                test_run=True,
                n_test_frames=3,
                temporal_options={"min_length_seconds": 0.0},
            )

        self.assertTrue(success)
        self.video.refresh_from_db()
        state = self.video.get_or_create_state()
        self.assertTrue(state.initial_prediction_completed)
        self.assertTrue(state.lvs_created)
        self.assertEqual(self.video.sequences, {self.predicted_label.name: [[10, 13]]})

        prediction_meta = VideoPredictionMeta.objects.get(
            video_file=self.video,
            model_meta=self.model_meta,
        )
        segment = LabelVideoSegment.objects.get(
            video_file=self.video,
            label=self.predicted_label,
            prediction_meta=prediction_meta,
        )
        self.assertIsNotNone(segment.source)
        source = segment.source
        assert source is not None
        self.assertEqual(source.name, "prediction")
        self.assertEqual(segment.start_frame_number, 10)
        self.assertEqual(segment.end_frame_number, 13)

        self.dataset.video_annotations.add(segment)
        return segment

    def _materialize_temporal_prediction_annotations(self) -> LabelVideoSegment:
        segment = self._run_temporal_inference_without_io()

        stats = ensure_prediction_segment_annotations(
            video_ids=[self.video.pk],
            information_source_name="prediction_annotation",
            commit=True,
        )

        self.assertEqual(stats["eligible_prediction_segments"], 1)
        self.assertEqual(stats["segments_processed"], 1)
        self.assertEqual(stats["annotations_created"], len(self.frames))
        return segment

    def _load_temporal_frame_task(self, *, exclude_annotated: bool = False):
        request = self.factory.get(
            "/api/media/annotations/frames/random-task/",
            {
                "video_id": str(self.video.pk),
                "label_group_id": str(self.label_set.pk),
                "target_label": self.predicted_label.name,
                "limit": "1",
                "ai_dataset_name": str(self.dataset.name),
                "ai_dataset_type": str(self.dataset.dataset_type),
                "dataset_frame_filter": "segments",
                "prediction_segments_only": "true",
                "information_source_name": self.manual_source.name,
                "annotator": "alice",
                "exclude_annotated": "true" if exclude_annotated else "false",
            },
        )
        with patch(
            "endoreg_db.models.state.frame_annotation.random.randint",
            return_value=0,
        ):
            return self.random_task_view(request)

    def test_temporal_predictions_feed_frame_annotation_tasks(self):
        self._materialize_temporal_prediction_annotations()

        response = self._load_temporal_frame_task()
        data = json.loads(response.content)

        self.assertEqual(response.status_code, 200, data)
        self.assertEqual(data["selection_strategy"], "dataset_segments")
        self.assertEqual(
            data["segment_bucket_counts"], {str(self.predicted_label.pk): 3}
        )
        self.assertEqual(
            data["selected_label_counts"], {str(self.predicted_label.pk): 1}
        )

        task = data["task"]
        self.assertEqual(task["frame_file_type"], "processed")
        self.assertIn("file_type=processed", task["decoded_frame_stream_path"])
        self.assertFalse(self.video.frames.filter(is_extracted=True).exists())
        self.assertEqual(task["frame_id"], self.frames[0].pk)
        self.assertEqual(task["dataset_selection_label_id"], self.predicted_label.pk)
        self.assertEqual(task["suggested_label_ids"], [self.predicted_label.pk])
        self.assertEqual(
            {label["id"] for label in task["label_options"]},
            {self.predicted_label.pk, self.other_label.pk},
        )

        prediction_annotations = task["prediction_annotations"]
        self.assertEqual(len(prediction_annotations), 1)
        self.assertEqual(prediction_annotations[0]["label_id"], self.predicted_label.pk)
        self.assertEqual(
            prediction_annotations[0]["information_source_name"],
            "prediction_annotation",
        )

    def test_prediction_model_list_exposes_local_and_huggingface_options(self):
        request = self.factory.get("/api/media/videos/prediction-models/list/")

        response = prediction_model_list(request)
        data = json.loads(response.content)

        self.assertEqual(response.status_code, 200, data)
        model_ids = {model["id"] for model in data["models"]}
        self.assertIn(self.model_meta.pk, model_ids)
        self.assertEqual(
            data["default_huggingface_model_id"],
            "wg-lux/colo_segmentation_RegNetX800MF_base",
        )
        self.assertEqual(
            data["default_labelset_name"],
            "multilabel_classification_colonoscopy_default",
        )
        self.assertEqual(
            data["huggingface_models"][0]["model_id"],
            "wg-lux/colo_segmentation_RegNetX800MF_base",
        )

    def test_rerun_prediction_segments_rejects_non_object_payload(self):
        request = self.factory.post(
            f"/api/media/videos/{self.video.pk}/segments/rerun-predictions/",
            ["not", "an", "object"],
            format="json",
        )

        with patch(
            "endoreg_db.views.video.ai.label.dispatch_video_temporal_inference"
        ) as dispatch:
            response = rerun_prediction_segments(request, self.video.pk)

        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(response.data["error_type"], "invalid_options")
        dispatch.assert_not_called()

    def test_rerun_prediction_segments_dispatches_temporal_inference_job(
        self,
    ):
        prediction_source = InformationSource.objects.create(name="prediction")
        old_prediction_meta = VideoPredictionMeta.objects.create(
            video_file=self.video,
            model_meta=self.model_meta,
        )
        old_segment = LabelVideoSegment.objects.create(
            video_file=self.video,
            label=self.other_label,
            start_frame_number=1,
            end_frame_number=3,
            source=prediction_source,
            prediction_meta=old_prediction_meta,
        )

        request = self.factory.post(
            f"/api/media/videos/{self.video.pk}/segments/rerun-predictions/",
            {
                "model_meta_id": self.model_meta.pk,
                "temporal_model": "markov",
                "temporal_smoothing_enabled": False,
                "delete_frames_after": False,
            },
            format="json",
        )

        with patch(
            "endoreg_db.views.video.ai.label.dispatch_video_temporal_inference",
            return_value=TemporalInferenceDispatchResult(
                task_id="temporal-task",
                mode="celery",
                status="queued",
                video_id=self.video.pk,
                model_meta_id=self.model_meta.pk,
                queue="inference",
                history_id=123,
            ),
        ) as dispatch:
            response = rerun_prediction_segments(request, self.video.pk)
        data = json.loads(response.content)

        self.assertEqual(response.status_code, 202, data)
        self.assertEqual(data["status"], "queued")
        self.assertEqual(data["job"]["task_id"], "temporal-task")
        self.assertEqual(data["prediction_segments_count"], 1)
        self.assertEqual(data["model_meta"]["id"], self.model_meta.pk)
        self.assertTrue(LabelVideoSegment.objects.filter(pk=old_segment.pk).exists())
        dispatch.assert_called_once_with(
            video_id=self.video.pk,
            model_meta_id=self.model_meta.pk,
            replace_prediction_segments=True,
            delete_frames_after=False,
            ocr_frame_fraction=0.001,
            ocr_cap=10,
            temporal_options={
                "temporal_model": "markov",
                "temporal_smoothing_enabled": False,
            },
            test_run=False,
            n_test_frames=10,
        )

    def test_rerun_prediction_segments_reports_inline_completion(self):
        request = self.factory.post(
            f"/api/media/videos/{self.video.pk}/segments/rerun-predictions/",
            {"model_meta_id": self.model_meta.pk},
            format="json",
        )

        with patch(
            "endoreg_db.views.video.ai.label.dispatch_video_temporal_inference",
            return_value=TemporalInferenceDispatchResult(
                task_id="temporal-inline-task",
                mode="inline",
                status="completed",
                video_id=self.video.pk,
                model_meta_id=self.model_meta.pk,
                queue="inference",
                history_id=456,
                deleted_prediction_segments=2,
                prediction_segments_count=3,
            ),
        ):
            response = rerun_prediction_segments(request, self.video.pk)
        data = json.loads(response.content)

        self.assertEqual(response.status_code, 200, data)
        self.assertEqual(data["status"], "completed")
        self.assertEqual(data["deleted_prediction_segments"], 2)
        self.assertEqual(data["prediction_segments_count"], 3)

    def test_rerun_prediction_segments_reports_pending_after_rebuild(self):
        request = self.factory.post(
            f"/api/media/videos/{self.video.pk}/segments/rerun-predictions/",
            {"model_meta_id": self.model_meta.pk},
            format="json",
        )

        with patch(
            "endoreg_db.views.video.ai.label.dispatch_video_temporal_inference",
            return_value=TemporalInferenceDispatchResult(
                task_id="",
                mode="celery",
                status="pending_after_rebuild",
                video_id=self.video.pk,
                model_meta_id=self.model_meta.pk,
                queue="inference",
                history_id=456,
                reason="video_reprocessing_active",
                message="Prediction will start after frame rebuild finishes.",
                blocked_by_history_id=123,
            ),
        ):
            response = rerun_prediction_segments(request, self.video.pk)
        data = json.loads(response.content)

        self.assertEqual(response.status_code, 202, data)
        self.assertTrue(data["success"])
        self.assertFalse(data["queued"])
        self.assertTrue(data["pending"])
        self.assertEqual(data["status"], "pending_after_rebuild")
        self.assertEqual(data["reason"], "video_reprocessing_active")
        self.assertEqual(data["blocked_by_history_id"], 123)
        self.assertEqual(data["job"]["task_id"], "")
        self.assertEqual(data["job"]["history_id"], 456)

    def test_rerun_prediction_segments_reports_busy_reprocessing_conflict(self):
        request = self.factory.post(
            f"/api/media/videos/{self.video.pk}/segments/rerun-predictions/",
            {"model_meta_id": self.model_meta.pk},
            format="json",
        )

        with patch(
            "endoreg_db.views.video.ai.label.dispatch_video_temporal_inference",
            return_value=TemporalInferenceDispatchResult(
                task_id="reprocessing-task",
                mode="celery",
                status="busy",
                video_id=self.video.pk,
                model_meta_id=self.model_meta.pk,
                queue="inference",
                history_id=456,
                reason="video_reprocessing_active",
                message="Video reprocessing is active. Prediction was not queued.",
                blocked_by_history_id=789,
            ),
        ):
            response = rerun_prediction_segments(request, self.video.pk)
        data = json.loads(response.content)

        self.assertEqual(response.status_code, 409, data)
        self.assertFalse(data["success"])
        self.assertFalse(data["queued"])
        self.assertFalse(data["pending"])
        self.assertEqual(data["status"], "busy")
        self.assertEqual(data["reason"], "video_reprocessing_active")
        self.assertEqual(data["blocked_by_history_id"], 789)

    def test_rerun_prediction_segments_rejects_prediction_segment_append(self):
        request = self.factory.post(
            f"/api/media/videos/{self.video.pk}/segments/rerun-predictions/",
            {
                "model_meta_id": self.model_meta.pk,
                "replace_prediction_segments": False,
            },
            format="json",
        )

        with patch(
            "endoreg_db.views.video.ai.label.dispatch_video_temporal_inference",
            side_effect=AssertionError("unsafe append rerun must not dispatch"),
        ):
            response = rerun_prediction_segments(request, self.video.pk)
        data = json.loads(response.content)

        self.assertEqual(response.status_code, 400, data)
        self.assertEqual(data["error_type"], "invalid_options")
        self.assertIn("replace existing prediction segments", data["error"])

    def test_rerun_prediction_segments_rejects_unknown_temporal_option(self):
        request = self.factory.post(
            f"/api/media/videos/{self.video.pk}/segments/rerun-predictions/",
            {
                "model_meta_id": self.model_meta.pk,
                "typo_threshold": 0.7,
            },
            format="json",
        )

        with patch(
            "endoreg_db.views.video.ai.label.dispatch_video_temporal_inference",
            side_effect=AssertionError("invalid options must not dispatch"),
        ) as dispatch:
            response = rerun_prediction_segments(request, self.video.pk)
        data = json.loads(response.content)

        self.assertEqual(response.status_code, 400, data)
        self.assertEqual(data["error_type"], "invalid_temporal_options")
        self.assertIn("unknown temporal request options: typo_threshold", data["error"])
        dispatch.assert_not_called()

    def test_manual_frame_annotation_after_temporal_prediction_excludes_completed_target(
        self,
    ):
        self._materialize_temporal_prediction_annotations()
        first_response = self._load_temporal_frame_task()
        data = json.loads(first_response.content)
        self.assertEqual(first_response.status_code, 200, data)
        first_task = data["task"]

        annotations = [
            {
                "frame_id": first_task["frame_id"],
                "label_id": label["id"],
                "information_source_name": self.manual_source.name,
                "annotator": "alice",
                "value": label["id"] == self.predicted_label.pk,
                "external_annotation_id": f"manual-{first_task['frame_id']}-{label['id']}",
            }
            for label in first_task["label_options"]
        ]
        request = self.factory.post(
            "/api/media/annotations/frames/bulk-upsert/",
            {"video_id": self.video.pk, "annotations": annotations},
            format="json",
        )

        upsert_response = self.bulk_upsert_view(request)
        upsert_data = json.loads(upsert_response.content)
        self.assertEqual(upsert_response.status_code, 200, upsert_data)
        self.assertEqual(upsert_data["upserted_count"], len(annotations))
        self.assertTrue(
            ImageClassificationAnnotation.objects.filter(
                frame_id=first_task["frame_id"],
                label=self.predicted_label,
                information_source=self.manual_source,
                annotator="alice",
                value=True,
            ).exists()
        )

        next_response = self._load_temporal_frame_task(exclude_annotated=True)
        next_data = json.loads(next_response.content)
        self.assertEqual(next_response.status_code, 200, next_data)
        next_task = next_data["task"]
        self.assertNotEqual(next_task["frame_id"], first_task["frame_id"])
        self.assertEqual(next_task["frame_id"], self.frames[1].pk)
