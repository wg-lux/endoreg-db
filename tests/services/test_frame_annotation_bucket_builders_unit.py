from __future__ import annotations

import random
from unittest.mock import patch

from django.test import TestCase

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models import (
    AIDataSet,
    Center,
    Frame,
    ImageClassificationAnnotation,
    InformationSource,
    Label,
    LabelSet,
    LabelVideoSegment,
    VideoFile,
)
from endoreg_db.services.annotations.workflow import (
    build_annotation_frame_buckets,
    build_dataset_candidate_frame_ids,
    build_dataset_target_buckets,
    build_segment_frame_buckets,
    merge_frame_buckets,
)


class FrameAnnotationBucketBuilderUnitTests(TestCase):
    def setUp(self) -> None:
        self.center = Center.objects.create(name="queue-bucket-unit-center")
        self.video = VideoFile.objects.create(
            center=self.center,
            raw_video_hash="queue-bucket-unit-video",
            original_file_name="queue_bucket_unit.mp4",
            fps=25.0,
            frame_count=5,
        )
        self.frames = [
            Frame.objects.create(
                video=self.video,
                frame_number=frame_number,
                relative_path=f"frame_{frame_number:07d}.jpg",
                is_extracted=frame_number != 4,
            )
            for frame_number in range(5)
        ]
        self.manual_source = InformationSource.objects.create(name="manual_annotation")
        self.prediction_source = InformationSource.objects.create(name="prediction")
        self.target_label = Label.objects.create(name="Queue Target")
        self.segment_label = Label.objects.create(name="Queue Segment")
        self.excluded_label = Label.objects.create(name="Queue Excluded")
        self.label_set = LabelSet.objects.create(
            name="queue-bucket-unit-label-set",
            version=1,
        )
        self.label_set.labels.add(self.target_label, self.segment_label)
        self.dataset = AIDataSet.objects.create(
            name="queue-bucket-unit-dataset",
            dataset_type=AIDataSet.DATASET_TYPE_IMAGE,
            ai_model_type=AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL,
        )

    def _annotation(
        self,
        *,
        frame: Frame,
        label: Label,
        value: bool,
        source: InformationSource | None = None,
        annotator: str = "queue-bucket-unit",
    ) -> ImageClassificationAnnotation:
        return ImageClassificationAnnotation.objects.create(
            frame=frame,
            label=label,
            value=value,
            information_source=source or self.manual_source,
            annotator=annotator,
        )

    def _segment(
        self,
        *,
        label: Label,
        source: InformationSource,
        start_frame_number: int,
        end_frame_number: int,
    ) -> LabelVideoSegment:
        return LabelVideoSegment.objects.create(
            video_file=self.video,
            label=label,
            source=source,
            start_frame_number=start_frame_number,
            end_frame_number=end_frame_number,
        )

    def test_target_builder_returns_empty_for_inapplicable_inputs(self) -> None:
        # Arrange
        video_dataset = AIDataSet.objects.create(
            name="queue-bucket-video-dataset",
            dataset_type=AIDataSet.DATASET_TYPE_VIDEO,
            ai_model_type=AIDataSet.AI_MODEL_TYPE_VIDEO_SEGMENT_CLASSIFICATION,
        )

        # Act
        without_dataset = build_dataset_target_buckets(
            dataset=None,
            target_label=self.target_label,
            require_extracted_frames=True,
        )
        without_target = build_dataset_target_buckets(
            dataset=self.dataset,
            target_label=None,
            require_extracted_frames=True,
        )
        wrong_dataset_type = build_dataset_target_buckets(
            dataset=video_dataset,
            target_label=self.target_label,
            require_extracted_frames=True,
        )
        empty_dataset = build_dataset_target_buckets(
            dataset=self.dataset,
            target_label=self.target_label,
            require_extracted_frames=True,
        )

        # Assert
        assert without_dataset == {}
        assert without_target == {}
        assert wrong_dataset_type == {}
        assert empty_dataset == {}

    def test_target_builder_classifies_frames_with_positive_precedence(self) -> None:
        # Arrange
        annotations = [
            self._annotation(
                frame=self.frames[0], label=self.target_label, value=False
            ),
            self._annotation(
                frame=self.frames[0],
                label=self.target_label,
                value=True,
                source=self.prediction_source,
            ),
            self._annotation(
                frame=self.frames[1], label=self.target_label, value=False
            ),
            self._annotation(
                frame=self.frames[2], label=self.segment_label, value=True
            ),
            self._annotation(frame=self.frames[4], label=self.target_label, value=True),
        ]
        self.dataset.image_annotations.add(*annotations)

        # Act
        extracted_buckets = build_dataset_target_buckets(
            dataset=self.dataset,
            target_label=self.target_label,
            require_extracted_frames=True,
        )
        all_buckets = build_dataset_target_buckets(
            dataset=self.dataset,
            target_label=self.target_label,
            require_extracted_frames=False,
        )

        # Assert
        assert extracted_buckets == {
            "positive": {self.frames[0].pk},
            "negative": {self.frames[1].pk},
            "unknown": {self.frames[2].pk},
        }
        assert all_buckets == {
            "positive": {self.frames[0].pk, self.frames[4].pk},
            "negative": {self.frames[1].pk},
            "unknown": {self.frames[2].pk},
        }

    def test_annotation_builder_filters_value_label_set_and_extraction(self) -> None:
        # Arrange
        annotations = [
            self._annotation(frame=self.frames[0], label=self.target_label, value=True),
            self._annotation(
                frame=self.frames[0],
                label=self.target_label,
                value=True,
                source=self.prediction_source,
            ),
            self._annotation(
                frame=self.frames[1], label=self.target_label, value=False
            ),
            self._annotation(
                frame=self.frames[2], label=self.segment_label, value=True
            ),
            self._annotation(
                frame=self.frames[3], label=self.excluded_label, value=True
            ),
            self._annotation(frame=self.frames[4], label=self.target_label, value=True),
        ]
        self.dataset.image_annotations.add(*annotations)

        # Act
        extracted_buckets = build_annotation_frame_buckets(
            dataset=self.dataset,
            label_set=self.label_set,
            require_extracted_frames=True,
        )
        all_buckets = build_annotation_frame_buckets(
            dataset=self.dataset,
            label_set=self.label_set,
            require_extracted_frames=False,
        )
        no_dataset_buckets = build_annotation_frame_buckets(
            dataset=None,
            label_set=self.label_set,
            require_extracted_frames=True,
        )

        # Assert
        assert extracted_buckets == {
            self.target_label.pk: {self.frames[0].pk},
            self.segment_label.pk: {self.frames[2].pk},
        }
        assert all_buckets == {
            self.target_label.pk: {self.frames[0].pk, self.frames[4].pk},
            self.segment_label.pk: {self.frames[2].pk},
        }
        assert no_dataset_buckets == {}

    def test_segment_builder_applies_prediction_label_and_frame_boundaries(
        self,
    ) -> None:
        # Arrange
        prediction_segment = self._segment(
            label=self.segment_label,
            source=self.prediction_source,
            start_frame_number=1,
            end_frame_number=5,
        )
        overlapping_prediction_segment = self._segment(
            label=self.segment_label,
            source=self.prediction_source,
            start_frame_number=2,
            end_frame_number=4,
        )
        manual_segment = self._segment(
            label=self.target_label,
            source=self.manual_source,
            start_frame_number=0,
            end_frame_number=2,
        )
        excluded_segment = self._segment(
            label=self.excluded_label,
            source=self.prediction_source,
            start_frame_number=0,
            end_frame_number=1,
        )
        self.dataset.video_annotations.add(
            prediction_segment,
            overlapping_prediction_segment,
            manual_segment,
            excluded_segment,
        )

        # Act
        prediction_extracted = build_segment_frame_buckets(
            dataset=self.dataset,
            label_set=self.label_set,
            only_prediction_segments=True,
            require_extracted_frames=True,
        )
        all_segments_and_frames = build_segment_frame_buckets(
            dataset=self.dataset,
            label_set=self.label_set,
            only_prediction_segments=False,
            require_extracted_frames=False,
        )
        no_dataset_buckets = build_segment_frame_buckets(
            dataset=None,
            label_set=self.label_set,
            only_prediction_segments=True,
            require_extracted_frames=True,
        )

        # Assert
        assert prediction_extracted == {
            self.segment_label.pk: {
                self.frames[1].pk,
                self.frames[2].pk,
                self.frames[3].pk,
            }
        }
        assert all_segments_and_frames == {
            self.target_label.pk: {self.frames[0].pk, self.frames[1].pk},
            self.segment_label.pk: {
                self.frames[1].pk,
                self.frames[2].pk,
                self.frames[3].pk,
                self.frames[4].pk,
            },
        }
        assert no_dataset_buckets == {}

    def test_candidate_builder_unions_annotations_and_prediction_segments(
        self,
    ) -> None:
        # Arrange
        negative_annotation = self._annotation(
            frame=self.frames[0], label=self.target_label, value=False
        )
        excluded_annotation = self._annotation(
            frame=self.frames[1], label=self.excluded_label, value=True
        )
        unextracted_annotation = self._annotation(
            frame=self.frames[4], label=self.target_label, value=True
        )
        prediction_segment = self._segment(
            label=self.segment_label,
            source=self.prediction_source,
            start_frame_number=2,
            end_frame_number=4,
        )
        self.dataset.image_annotations.add(
            negative_annotation,
            excluded_annotation,
            unextracted_annotation,
        )
        self.dataset.video_annotations.add(prediction_segment)

        # Act
        extracted_candidates = build_dataset_candidate_frame_ids(
            dataset=self.dataset,
            label_set=self.label_set,
            only_prediction_segments=True,
            require_extracted_frames=True,
        )
        all_candidates = build_dataset_candidate_frame_ids(
            dataset=self.dataset,
            label_set=self.label_set,
            only_prediction_segments=True,
            require_extracted_frames=False,
        )

        # Assert
        assert extracted_candidates == {
            self.frames[0].pk,
            self.frames[2].pk,
            self.frames[3].pk,
        }
        assert all_candidates == {
            self.frames[0].pk,
            self.frames[2].pk,
            self.frames[3].pk,
            self.frames[4].pk,
        }

    def test_candidate_builder_distinguishes_no_dataset_from_empty_dataset(
        self,
    ) -> None:
        # Arrange / Act
        without_dataset = build_dataset_candidate_frame_ids(
            dataset=None,
            label_set=None,
            only_prediction_segments=True,
            require_extracted_frames=True,
        )
        empty_dataset = build_dataset_candidate_frame_ids(
            dataset=self.dataset,
            label_set=None,
            only_prediction_segments=True,
            require_extracted_frames=True,
        )

        # Assert
        assert without_dataset is None
        assert empty_dataset == set()

    def test_merge_builder_unions_matching_labels_and_removes_empty_buckets(
        self,
    ) -> None:
        # Arrange
        annotation_buckets: dict[int, set[int]] = {
            self.target_label.pk: {self.frames[0].pk},
            self.segment_label.pk: set(),
        }
        segment_buckets: dict[int, set[int]] = {
            self.target_label.pk: {self.frames[0].pk, self.frames[1].pk},
            self.segment_label.pk: {self.frames[2].pk},
        }

        # Act
        merged = merge_frame_buckets(annotation_buckets, segment_buckets)

        # Assert
        assert merged == {
            self.target_label.pk: {self.frames[0].pk, self.frames[1].pk},
            self.segment_label.pk: {self.frames[2].pk},
        }

    def test_annotation_query_count_is_independent_of_row_count(self) -> None:
        from endoreg_db.services.annotations.buckets import (
            build_dataset_label_distribution,
        )

        for count in (1, 100):
            annotations = [
                self._annotation(
                    frame=self.frames[0],
                    label=self.target_label,
                    value=True,
                    annotator=f"scale-{count}-{index}",
                )
                for index in range(count)
            ]
            self.dataset.image_annotations.add(*annotations)
            with self.assertNumQueries(1):
                buckets = build_annotation_frame_buckets(
                    dataset=self.dataset,
                    label_set=self.label_set,
                    require_extracted_frames=True,
                )
            self.assertEqual(buckets, {self.target_label.pk: {self.frames[0].pk}})
            with self.assertNumQueries(2):
                distribution = build_dataset_label_distribution(
                    dataset=self.dataset, label_set=self.label_set
                )
            self.assertEqual(
                distribution[self.target_label.pk]["frame_positive"],
                1 if count == 1 else 101,
            )

    def test_reused_segment_buckets_require_only_annotation_query(self) -> None:
        with self.assertNumQueries(1):
            candidates = build_dataset_candidate_frame_ids(
                dataset=self.dataset,
                label_set=self.label_set,
                only_prediction_segments=False,
                require_extracted_frames=True,
                segment_frame_buckets={self.target_label.pk: {self.frames[0].pk}},
            )
        self.assertEqual(candidates, {self.frames[0].pk})

    def test_overlapping_segments_use_one_frame_query_per_video(self) -> None:
        segments = [
            self._segment(
                label=self.segment_label,
                source=self.manual_source,
                start_frame_number=0,
                end_frame_number=4,
            )
            for _ in range(50)
        ]
        self.dataset.video_annotations.add(*segments)
        with self.assertNumQueries(2):
            buckets = build_segment_frame_buckets(
                dataset=self.dataset,
                label_set=self.label_set,
                only_prediction_segments=False,
                require_extracted_frames=True,
            )
        self.assertEqual(
            buckets, {self.segment_label.pk: {frame.pk for frame in self.frames[:4]}}
        )

    def test_segment_batches_preserve_label_order_over_sparse_videos(self) -> None:
        Frame.objects.filter(pk=self.frames[0].pk).update(is_extracted=False)
        second_video = VideoFile.objects.create(
            center=self.center,
            raw_video_hash="queue-bucket-sparse-video",
            frame_count=5,
        )
        second_frames = {
            number: Frame.objects.create(
                video=second_video,
                frame_number=number,
                relative_path=f"frame_{number:07d}.jpg",
                is_extracted=number != 2,
            )
            for number in (0, 2, 4)
        }
        self.dataset.video_annotations.add(
            self._segment(
                label=self.segment_label,
                source=self.manual_source,
                start_frame_number=0,
                end_frame_number=1,
            ),
            self._segment(
                label=self.target_label,
                source=self.manual_source,
                start_frame_number=1,
                end_frame_number=3,
            ),
            self._segment(
                label=self.target_label,
                source=self.manual_source,
                start_frame_number=3,
                end_frame_number=4,
            ),
            LabelVideoSegment.objects.create(
                video_file=second_video,
                label=self.segment_label,
                source=self.manual_source,
                start_frame_number=0,
                end_frame_number=4,
            ),
        )

        with patch("endoreg_db.services.annotations.buckets._NATIVE_ROW_BATCH_SIZE", 2):
            with self.assertNumQueries(3):
                extracted = build_segment_frame_buckets(
                    dataset=self.dataset,
                    label_set=self.label_set,
                    only_prediction_segments=False,
                    require_extracted_frames=True,
                )
            with self.assertNumQueries(3):
                all_frames = build_segment_frame_buckets(
                    dataset=self.dataset,
                    label_set=self.label_set,
                    only_prediction_segments=False,
                    require_extracted_frames=False,
                )

        assert list(extracted) == [self.segment_label.pk, self.target_label.pk]
        assert extracted == {
            self.segment_label.pk: {second_frames[0].pk},
            self.target_label.pk: {frame.pk for frame in self.frames[1:4]},
        }
        assert all_frames == {
            self.segment_label.pk: {
                self.frames[0].pk,
                second_frames[0].pk,
                second_frames[2].pk,
            },
            self.target_label.pk: {frame.pk for frame in self.frames[1:4]},
        }

    def test_sampler_evaluates_candidate_eligibility_once_per_batch(self) -> None:
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from endoreg_db.services.annotations.sampling import FrameQueueSampler
        from tests.models.state.test_frame_annotation import queue_spec

        candidate_ids = {frame.pk for frame in self.frames}
        sampler = FrameQueueSampler(
            queue_spec(limit=4, label_set=self.label_set, exclude_annotated=False),
            candidate_ids,
        )
        expected_ids = sorted(frame.pk for frame in self.frames[:4])
        expected_rng = random.Random(802)
        actual_rng = random.Random(802)
        expected_order: list[int] = []
        while expected_ids:
            index = expected_rng.randint(0, len(expected_ids) - 1)
            expected_order.append(expected_ids[index])
            expected_ids[index] = expected_ids[-1]
            expected_ids.pop()

        excluded = {expected_order[0]}
        actual_order: list[int] = []
        with (
            CaptureQueriesContext(connection) as queries,
            patch(
                "endoreg_db.services.annotations.sampling.random.randint",
                actual_rng.randint,
            ),
        ):
            for _ in range(3):
                frame = sampler.pick(candidate_ids, excluded)
                self.assertIsNotNone(frame)
                if frame is not None:
                    excluded.add(frame.id)
                    actual_order.append(frame.id)
            self.assertIsNone(sampler.pick(candidate_ids, excluded))
        self.assertEqual(actual_order, expected_order[1:])
        self.assertEqual(actual_rng.getstate(), expected_rng.getstate())
        self.assertEqual(excluded, {frame.pk for frame in self.frames[:4]})
        self.assertEqual(len(queries), 4)
        self.assertEqual(sum(" IN (" in query["sql"] for query in queries), 1)

    def test_candidate_pool_draws_use_ordered_membership_and_cache_empty_pools(
        self,
    ) -> None:
        pools = native.FrameQueueCandidatePools([8, 2, 3, 8, 7])
        assert pools.pool_size(0) is None
        assert pools.prepare_pool(({7, 2, 1}, 0)) == 2
        assert pools.prepare_pool((None, 1)) == 4
        assert pools.draw(0, -1) == (7, 1)
        assert pools.draw(0, 0) == (2, 0)
        assert pools.prepare_pool(({8}, 0)) == 0
        assert pools.draw(1, 0) == (2, 3)
        assert pools.draw(1, 0) == (8, 2)
        with self.assertRaisesRegex(IndexError, "list index out of range"):
            pools.draw(1, -3)
        assert pools.pool_size(1) == 2

    def test_balanced_label_rank_uses_selection_count_then_total_and_identity(
        self,
    ) -> None:
        assert native.rank_annotation_queue_labels(
            [(1, 1, 0), (10, 0, 7), (9, 0, 3), (2, 0, 7), (9, 0, 3)]
        ) == [9, 9, 2, 10, 1]
