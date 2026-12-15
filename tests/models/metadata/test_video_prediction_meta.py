# pyright: reportPrivateUsage=false
from typing import cast
from unittest.mock import Mock

import numpy as np
import pytest

from endoreg_db.models import (
    AiModel,
    Center,
    Frame,
    ImageClassificationAnnotation,
    Label,
    LabelSet,
    LabelType,
    ModelMeta,
    VideoFile,
)
from tests.helpers.video_timeline import constant_rate_video_metadata
from endoreg_db.models.metadata import video_prediction_meta as prediction_module
from endoreg_db.models.metadata.video_prediction_meta import (
    VideoPredictionMeta,
    _confidence_array_from_predictions,
)


def _prediction_str(prediction_meta: VideoPredictionMeta) -> str:
    return "prediction"


@pytest.mark.parametrize(
    "scores",
    [
        [],
        [(0, 0.1)],
        [(1, 0.9)],
        [(0, 0.1), (0, 0.5)],
        [(-1, 0.1), (1, 0.8)],
        [(0, 0.1), (1, 0.8), (2, 0.9)],
        [(0, None)],
        [(0, float("nan"))],
        [(0, 1.1)],
        [(0, -0.1)],
    ],
)
def test_confidence_array_rejects_incomplete_or_invalid_scores(
    scores: list[tuple[int, float | None]],
) -> None:
    with pytest.raises(ValueError):
        _confidence_array_from_predictions(scores, num_frames=2)


@pytest.fixture
def prediction_meta(
    unique_ai_model: AiModel, base_labelset: LabelSet
) -> VideoPredictionMeta:
    label_type = LabelType.objects.create(name="prediction-matrix")
    base_labelset.labels.add(
        *[
            Label.objects.create(name=name, label_type=label_type)
            for name in ("first", "second")
        ]
    )
    return VideoPredictionMeta.objects.create(
        model_meta=ModelMeta.objects.create(
            name="binary", version="1", model=unique_ai_model, labelset=base_labelset
        ),
        video_file=VideoFile.objects.create(
            raw_video_hash="test-prediction",
            center=Center.objects.create(name="prediction"),
            frame_count=2,
            meta=constant_rate_video_metadata(fps_num=25, frame_count=2),
        ),
    )


def test_decisions_round_trip_and_reject_corruption(
    prediction_meta: VideoPredictionMeta,
) -> None:
    meta = prediction_meta
    assert meta.get_prediction_array() is None
    matrix = np.array([[1.0, 0.0], [1.0, 1.0]], order="F")
    meta.save_prediction_array(matrix)
    meta.refresh_from_db()
    restored = meta.get_prediction_array()
    assert restored is not None and restored.dtype == np.float64
    np.testing.assert_array_equal(restored, matrix)
    valid = bytes(meta.prediction_array)
    for payload in (valid[:-1], valid + b"x", valid[:-1] + b"\x00", b""):
        meta.prediction_array = payload
        with pytest.raises(ValueError):
            meta.get_prediction_array()
    meta.prediction_array = valid
    meta.get_video().processed_video_hash = "b" * 64
    with pytest.raises(ValueError, match="identity"):
        meta.get_prediction_array()


def test_invalid_decisions_never_persist(prediction_meta: VideoPredictionMeta) -> None:
    for matrix in (
        np.zeros((2, 2), dtype=np.int64),
        np.zeros((4,)),
        np.zeros((1, 4)),
        np.full((2, 2), np.nan),
        np.full((2, 2), 0.5),
    ):
        with pytest.raises(ValueError):
            prediction_meta.save_prediction_array(
                cast(prediction_module.PredictionArray, matrix)
            )
    prediction_meta.refresh_from_db()
    assert prediction_meta.get_prediction_array() is None
    prediction_meta.get_video().frame_count = prediction_module._MAX_CELLS
    with pytest.raises(ValueError, match="oversized"):
        prediction_meta.calculate_prediction_array()


def test_legacy_requires_explicit_complete_regeneration(
    prediction_meta: VideoPredictionMeta,
) -> None:
    meta = prediction_meta
    legacy = b"\x80\x04N."
    meta.prediction_array = legacy
    meta.save(update_fields=["prediction_array"])
    with pytest.raises(ValueError, match="Regenerate"):
        meta._get_or_calculate_prediction_array()
    with pytest.raises(ValueError, match="Missing frame"):
        meta.calculate_prediction_array()
    meta.refresh_from_db()
    assert bytes(meta.prediction_array) == legacy
    for index in range(2):
        frame = Frame.objects.create(
            video=meta.get_video(), frame_number=index, timestamp=index / 25
        )
        for column, label in enumerate(meta.get_label_list()):
            ImageClassificationAnnotation.objects.create(
                frame=frame,
                label=label,
                model_meta=meta.model_meta,
                value=column == index,
                float_value=float(column == index),
            )
    meta.calculate_prediction_array(window_size_in_seconds=0)
    meta.refresh_from_db()
    restored = meta.get_prediction_array()
    assert restored is not None
    np.testing.assert_array_equal(restored, np.eye(2))


def test_create_video_segments_delegates_each_non_empty_label(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_label = Mock(name="first_label")
    second_label = Mock(name="second_label")
    prediction_array = np.array(
        [
            [0.0, 1.0],
            [1.0, 1.0],
            [1.0, 0.0],
        ],
        dtype=np.float64,
    )
    prediction_meta = VideoPredictionMeta()
    create_for_label = Mock()

    monkeypatch.setattr(VideoPredictionMeta, "__str__", _prediction_str)
    monkeypatch.setattr(prediction_meta, "get_video", lambda: "video")
    monkeypatch.setattr(
        prediction_meta,
        "get_label_list",
        lambda: [first_label, second_label],
    )
    monkeypatch.setattr(
        prediction_meta,
        "_get_or_calculate_prediction_array",
        lambda: prediction_array,
    )
    monkeypatch.setattr(
        prediction_meta,
        "create_video_segments_for_label",
        create_for_label,
    )
    find_segments = Mock(return_value=[[(1, 3)], []])
    monkeypatch.setattr(prediction_module, "prediction_segments", find_segments)

    prediction_meta.create_video_segments(segment_length_threshold_in_s=1.0)

    find_segments.assert_called_once_with("video", prediction_array, 1.0)
    create_for_label.assert_called_once_with([(1, 3)], first_label)
