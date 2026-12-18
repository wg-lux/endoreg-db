from collections.abc import Mapping
from typing import Protocol, cast

import pytest
from django.core.exceptions import ObjectDoesNotExist
from django.test import TestCase

from endoreg_db.models import (
    Frame,
    ImageClassificationAnnotation,
    InformationSource,
    Label,
    LabelVideoSegment,
    VideoPredictionMeta,
)
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.serializers import LabelVideoSegmentSerializer
from endoreg_db.services.video_storage.workflow import persist_video_source_timeline
from endoreg_db.utils.file_operations import safe_rmtree
from lx_dtypes.models.contracts.video_segments import SegmentCrudPayload

from ..helpers.data_loader import load_data
from ..helpers.default_objects import (
    get_default_video_file,
    get_information_source_prediction,
    get_latest_segmentation_model,
)


class _SerializerErrors(Protocol):
    @property
    def errors(self) -> Mapping[str, object]: ...


class _VideoPredictionMetaWithModel(Protocol):
    model_meta: object


def _pk_int(value: object) -> int:
    pk = getattr(value, "pk", None)
    assert pk is not None
    return int(pk)


def _frame_id(frame: Frame) -> int:
    return _pk_int(frame)


def _video_id(video_file: VideoFile) -> int:
    return _pk_int(video_file)


def _video_frame_count(video_file: VideoFile) -> int:
    frame_count = video_file.frame_count
    assert frame_count is not None
    return int(frame_count)


def _segment_crud_data(
    *,
    video_file: VideoFile,
    label_id: int | None,
    start_time: float,
    end_time: float,
    label_name: str | None = None,
) -> Mapping[str, object]:
    return SegmentCrudPayload(
        video_id=_video_id(video_file),
        label_id=label_id,
        label_name=label_name,
        start_time=start_time,
        end_time=end_time,
    ).serializer_payload()


@pytest.mark.ffmpeg
class LabelVideoSegmentModelTest(TestCase):
    prediction_meta: _VideoPredictionMetaWithModel
    video_file: VideoFile
    segment: LabelVideoSegment
    source_prediction: InformationSource
    start_frame: int
    end_frame: int
    segment_frame_count: int

    @classmethod
    def setUpTestData(cls) -> None:
        load_data()

        ai_model_meta = get_latest_segmentation_model()
        cls.video_file = get_default_video_file()
        assert cls.video_file.raw_video_hash
        assert cls.video_file.center is not None
        assert cls.video_file.processor is not None
        metadata = cls.video_file.video_meta
        assert metadata is not None
        assert metadata.duration is not None and metadata.duration > 0
        with cls.video_file.ensure_local_raw_file() as source_path:
            persist_video_source_timeline(cls.video_file, source_path)
        assert cls.video_file.frame_count is not None, (
            "VideoFile frame_count should be set"
        )
        assert cls.video_file.frames.exists(), "Frame objects should be initialized"

        cls.source_prediction = get_information_source_prediction()
        prediction_meta, _ = VideoPredictionMeta.objects.get_or_create(
            video_file=cls.video_file, model_meta=ai_model_meta
        )
        cls.prediction_meta = cast(_VideoPredictionMetaWithModel, prediction_meta)

        video_frame_count = _video_frame_count(cls.video_file)
        assert video_frame_count >= 2
        cls.start_frame = min(10, video_frame_count - 2)
        cls.end_frame = min(cls.start_frame + 20, video_frame_count)
        assert cls.start_frame < cls.end_frame, (
            "The fixture must cover a non-empty segment"
        )
        cls.segment = LabelVideoSegment.create_from_video(
            source=cls.video_file,
            prediction_meta=cast(VideoPredictionMeta, cls.prediction_meta),
            label=Label.get_outside_label(),
            start_frame_number=cls.start_frame,
            end_frame_number=cls.end_frame,
        )
        cls.segment.source = cls.source_prediction
        cls.segment.save()

        cls.video_file.refresh_from_db()
        assert LabelVideoSegment.objects.filter(pk=cls.segment.pk).exists()
        cls.segment_frame_count = (
            cls.segment.end_frame_number - cls.segment.start_frame_number
        )

    @classmethod
    def tearDownClass(cls) -> None:
        try:
            frame_dir = cls.video_file.get_frame_dir_path()
            if frame_dir is not None:
                safe_rmtree(frame_dir)
            cls.video_file.delete_with_file()
        finally:
            super().tearDownClass()

    def test_create_label_video_segment(self):
        """Test creating a LabelVideoSegment and automatic state creation."""
        self.assertIsNotNone(self.segment)
        self.segment.refresh_from_db()
        try:
            self.assertIsNotNone(self.segment.state)
        except ObjectDoesNotExist:
            self.fail("LabelVideoSegment state was not created automatically.")

    def test_get_frames(self):
        """Test retrieving frames associated with the segment."""
        frames = self.segment.get_frames()
        frames_list = list(frames)
        self.assertEqual(len(frames_list), self.segment_frame_count)
        self.assertIsInstance(frames_list, list)
        self.assertTrue(
            all(
                self.segment.start_frame_number
                <= frame.frame_number
                < self.segment.end_frame_number
                for frame in frames_list
            )
        )

    def test_frames_not_extracted_initially(self):
        """Test that frames within the segment are not marked as extracted initially."""
        frames = self.segment.get_frames()
        self.assertGreater(frames.count(), 0, "Segment should contain frames")
        self.assertEqual(
            frames.filter(is_extracted=True).count(),
            0,
            "No frames should be extracted initially",
        )

    def test_segment_frame_materialization_is_rejected(self):
        """Annotation segments retain frame identities without creating a cache."""
        frames_before = list(
            self.segment.get_frames().values_list("pk", "frame_number", "timestamp")
        )
        with self.assertRaisesRegex(RuntimeError, "materialization is export-only"):
            self.segment.extract_segment_frame_files(overwrite=True)

        self.segment.refresh_from_db()
        self.assertEqual(
            list(
                self.segment.get_frames().values_list("pk", "frame_number", "timestamp")
            ),
            frames_before,
        )
        self.assertFalse(self.segment.get_frames().filter(is_extracted=True).exists())
        self.assertFalse(
            any(frame.file_path.exists() for frame in self.segment.get_frames())
        )

    def test_create_segment_with_video_seg_label_name(self):
        """
        Tests creating a LabelVideoSegment using a serializer with a label name and video ID.

        Verifies that the serializer validates the input data, successfully creates a segment, and assigns a Label instance to the segment.
        """
        v = self.video_file
        data = _segment_crud_data(
            video_file=v,
            label_id=None,
            label_name="appendix",
            start_time=v.frame_number_to_s(self.start_frame),
            end_time=v.frame_number_to_s(self.end_frame),
        )
        s = LabelVideoSegmentSerializer(data=data)
        assert s.is_valid(), cast(_SerializerErrors, s).errors
        segment = s.save()
        assert isinstance(segment.label, Label)

    def test_get_segment_len_in_s(self):
        """Persisted timestamps and the terminal duration define segment length."""
        self.segment.start_frame_number = 0
        self.segment.end_frame_number = _video_frame_count(self.video_file)
        self.assertAlmostEqual(
            self.segment.get_segment_len_in_s(), self.video_file.duration, places=4
        )
        start, end = self.video_file.frames.order_by("frame_number").values_list(
            "timestamp", flat=True
        )[:2]
        assert start is not None and end is not None
        # Nominal metadata cannot replace the persisted presentation timeline.
        self.segment.video_file.fps = 1.0
        self.segment.end_frame_number = 1
        self.assertAlmostEqual(
            self.segment.get_segment_len_in_s(), end - start, places=4
        )

    def test_get_frames_without_annotation(self):
        """Test retrieving frames that don't have annotations for the segment's label."""
        frames = list(self.segment.get_frames())
        self.assertGreater(len(frames), 0, "Segment should have frames")

        frames_without_anno = self.segment.get_frames_without_annotation(
            n_frames=self.segment_frame_count
        )
        self.assertEqual(len(frames_without_anno), self.segment_frame_count)
        self.assertListEqual(
            sorted([_frame_id(f) for f in frames_without_anno]),
            sorted([_frame_id(f) for f in frames]),
        )

        if frames:
            first_frame = frames[0]
            ImageClassificationAnnotation.objects.create(
                frame=first_frame,
                label=self.segment.label,
                model_meta=self.prediction_meta.model_meta,
                value=True,
                information_source=self.source_prediction,
            )

            frames_without_anno_after = self.segment.get_frames_without_annotation(
                n_frames=self.segment_frame_count
            )
            self.assertEqual(
                len(frames_without_anno_after), self.segment_frame_count - 1
            )
            self.assertNotIn(
                _frame_id(first_frame),
                [_frame_id(f) for f in frames_without_anno_after],
            )

            frames_without_anno_limited = self.segment.get_frames_without_annotation(
                n_frames=1
            )
            self.assertEqual(len(frames_without_anno_limited), 1)
            self.assertNotIn(
                _frame_id(first_frame),
                [_frame_id(f) for f in frames_without_anno_limited],
            )

    def test_generate_annotations(self):
        """Test generating ImageClassificationAnnotations for segment frames."""
        # Corrected filter using frame_id__in and the correct FK field name 'video'
        relevant_frame_ids = Frame.objects.filter(video=self.video_file).values_list(
            "id", flat=True
        )
        initial_annotation_count = ImageClassificationAnnotation.objects.filter(
            frame_id__in=relevant_frame_ids, label=self.segment.label
        ).count()
        self.assertEqual(initial_annotation_count, 0)

        # Ensure the segment source is correctly set before generating annotations
        self.segment.refresh_from_db()  # Refresh to be sure
        self.assertEqual(
            self.segment.source,
            self.source_prediction,
            "Segment source should be set to source_prediction",
        )

        self.segment.generate_annotations()

        # Check if annotations were created with the correct source
        final_annotation_count = ImageClassificationAnnotation.objects.filter(
            frame__video=self.video_file,
            label=self.segment.label,
            model_meta=self.prediction_meta.model_meta,
            information_source=self.source_prediction,
            value=True,
        ).count()
        self.assertEqual(final_annotation_count, self.segment_frame_count)

        self.segment.generate_annotations()  # Idempotency check
        idempotent_count = ImageClassificationAnnotation.objects.filter(
            frame__video=self.video_file,
            label=self.segment.label,
            model_meta=self.prediction_meta.model_meta,
            information_source=self.source_prediction,
        ).count()
        self.assertEqual(idempotent_count, self.segment_frame_count)

    def test_generate_annotations_is_scoped_by_explicit_annotator(self):
        """Different annotators can restart annotation without reusing another user's lock."""
        self.segment.generate_annotations(annotator="reviewer-one")
        self.segment.generate_annotations(annotator="reviewer-two")

        reviewer_one_count = ImageClassificationAnnotation.objects.filter(
            frame__video=self.video_file,
            label=self.segment.label,
            model_meta=self.prediction_meta.model_meta,
            information_source=self.source_prediction,
            annotator="reviewer-one",
        ).count()
        reviewer_two_count = ImageClassificationAnnotation.objects.filter(
            frame__video=self.video_file,
            label=self.segment.label,
            model_meta=self.prediction_meta.model_meta,
            information_source=self.source_prediction,
            annotator="reviewer-two",
        ).count()

        self.assertEqual(reviewer_one_count, self.segment_frame_count)
        self.assertEqual(reviewer_two_count, self.segment_frame_count)

        self.segment.generate_annotations(annotator="reviewer-two")
        idempotent_count = ImageClassificationAnnotation.objects.filter(
            frame__video=self.video_file,
            label=self.segment.label,
            model_meta=self.prediction_meta.model_meta,
            information_source=self.source_prediction,
            annotator="reviewer-two",
        ).count()
        self.assertEqual(idempotent_count, self.segment_frame_count)

    def test_get_annotations(self):
        """Test retrieving annotations associated with the segment."""
        self.assertEqual(self.segment.all_frame_annotations.count(), 0)

        self.segment.generate_annotations()

        segment_annotations = self.segment.all_frame_annotations
        self.assertEqual(segment_annotations.count(), self.segment_frame_count)

        manual_annotations = ImageClassificationAnnotation.objects.filter(
            frame__video=self.video_file,
            frame__frame_number__gte=self.segment.start_frame_number,
            frame__frame_number__lt=self.segment.end_frame_number,
            label=self.segment.label,
        )
        self.assertEqual(
            list(segment_annotations.order_by("pk")),
            list(manual_annotations.order_by("pk")),
        )

    def test_lvs_serializer_base(self) -> None:
        """
        Test serialization of the LabelVideoSegment.
        Tests whether the following fields are present in the serialized data:
        - id
        - video_id
        - label_id
        - start_frame_number
        - end_frame_number
        """
        serializer = LabelVideoSegmentSerializer(instance=self.segment)

        data = serializer.to_representation(self.segment)

        # data =serializer.validate(serializer.data)

        self.assertIn("id", data)
        self.assertIn("video_id", data)
        self.assertIn("label_id", data)
        self.assertIn("start_frame_number", data)
        self.assertIn("end_frame_number", data)

        label = self.segment.label
        assert label is not None

        self.assertEqual(data["label_id"], label.pk)

    def test_lvs_serializer_create_method(self) -> None:
        """
        Test creating a new LabelVideoSegment using the serializer.
        Tests whether the serializer can create a new segment with the correct fields.
        """
        label = Label.objects.first()
        assert label is not None
        label_id = _pk_int(label)
        frame_count = _video_frame_count(self.video_file)
        data = _segment_crud_data(
            video_file=self.video_file,
            label_id=label_id,
            start_time=self.video_file.frame_number_to_s(0),
            end_time=self.video_file.frame_number_to_s(frame_count),
        )

        serializer = LabelVideoSegmentSerializer(data=data)
        self.assertTrue(
            serializer.is_valid(), cast(_SerializerErrors, serializer).errors
        )

        segment = serializer.create(serializer.validated_data)
        print(f"Created segment: {segment}")
        self.assertIsNotNone(segment)
        self.assertIsInstance(segment, LabelVideoSegment)
        self.assertIsInstance(segment.video_file, VideoFile)
        self.assertIsInstance(segment.label, Label)
        self.assertIsInstance(segment.source, InformationSource)
        self.assertIsInstance(segment.start_frame_number, int)
        self.assertIsInstance(segment.end_frame_number, int)

    def test_lvs_serializer_create_method_rejects_time_past_duration(self) -> None:
        """
        Test that a segment timestamp past the authoritative duration is rejected.
        """
        from rest_framework import serializers

        label = Label.objects.first()
        assert label is not None
        label_id = _pk_int(label)
        duration = float(self.video_file.duration or 0)
        data = _segment_crud_data(
            video_file=self.video_file,
            label_id=label_id,
            start_time=0.0,
            end_time=duration + 0.2,
        )
        serializer = LabelVideoSegmentSerializer(data=data)
        self.assertTrue(
            serializer.is_valid(), cast(_SerializerErrors, serializer).errors
        )
        # Expect DRF ValidationError, not ValueError
        with self.assertRaises(serializers.ValidationError) as cm:
            serializer.create(serializer.validated_data)
        self.assertIn("exceeds video duration", str(cm.exception))
