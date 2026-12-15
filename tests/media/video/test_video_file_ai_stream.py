# pyright: reportPrivateUsage=false
from __future__ import annotations

import uuid
from pathlib import Path
from datetime import UTC, datetime
from collections.abc import Iterator
from typing import Any, Protocol, cast

import pytest
import numpy as np
import torch
from pytest import MonkeyPatch
from django.core.files.base import ContentFile, File
from lx_dtypes.models.contracts.ai_prediction import AiPredictionConfigPayload

from endoreg_db.models import (
    AiModel,
    Center,
    Frame,
    Label,
    LabelSet,
    ModelMeta,
    VideoFile,
)
from endoreg_db.services.video_files import _ai as video_file_ai
from endoreg_db.services.video_files._ai import VideoFrameScoreResult
from endoreg_db.schemas.video_storage import (
    VideoArtifactProbe,
    VideoSourceTimelineEvidence,
    VideoTimelineContract,
)


class _WritableFieldFile(Protocol):
    def save(self, name: str, content: File[bytes], save: bool = True) -> None: ...


class FakeModel:
    labels: list[str]

    def to(self, device: object) -> "FakeModel":
        return self

    def eval(self) -> "FakeModel":
        return self


class FakeMultilabelNet:
    @classmethod
    def load_from_checkpoint(
        cls,
        *args: object,
        **kwargs: object,
    ) -> FakeModel:
        assert kwargs["strict"] is True
        return FakeModel()


def test_remap_prediction_dict_preserves_score_list_shape() -> None:
    predictions = {
        "polyp": [0.2],
        "grasper": [0.7],
        "needle": [0.4],
        "outside": [0.0],
    }
    mapping = {
        "polyp": ["polyp"],
        "instrument": ["grasper", "needle"],
        "outside": ["outside"],
    }

    result = video_file_ai._remap_prediction_dict(predictions, mapping)

    assert result == {
        "polyp": [0.2],
        "instrument": [0.7],
        "outside": [0.0],
    }


def test_remap_prediction_dict_rejects_inconsistent_score_lengths() -> None:
    with pytest.raises(ValueError, match="equal lengths"):
        video_file_ai._remap_prediction_dict(
            {"polyp": [0.2], "instrument": [0.4, 0.7]},
            {"polyp": ["polyp"], "instrument": ["instrument"]},
        )


@pytest.mark.no_db
@pytest.mark.parametrize("sources", [[], ["needle"], ["needle", "grasper"]])
def test_remapping_rejects_missing_sources(sources: list[str]) -> None:
    with pytest.raises(ValueError, match="Missing prediction source"):
        video_file_ai._remap_prediction_dict(
            {"grasper": [0.9]}, {"instrument": sources}
        )


@pytest.mark.no_db
@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), float("-inf"), -0.1, 1.1]
)
def test_remapping_validates_probabilities_before_combining_sources(
    value: float,
) -> None:
    with pytest.raises(ValueError, match="probabilities"):
        video_file_ai._remap_prediction_dict(
            {"grasper": [0.8], "needle": [value]}, {"instrument": ["grasper", "needle"]}
        )


@pytest.mark.no_db
@pytest.mark.parametrize(
    "scores",
    [{}, {"outside": []}, {"outside": [float("nan")]}, {"outside": [0.1, 0.2]}],
)
def test_incomplete_frame_scores_cannot_be_published(
    scores: dict[str, list[float]],
) -> None:
    with pytest.raises(ValueError):
        video_file_ai._frame_score_result_from_merged_predictions(
            scores, ["outside"], device="cpu", frame_numbers=[1]
        )


@pytest.mark.no_db
@pytest.mark.parametrize(
    "payload", [b"", b"stub-weights", b"stub-weights" + bytes(4096)]
)
def test_inference_rejects_unavailable_weights(tmp_path: Path, payload: bytes) -> None:
    path = tmp_path / "model.ckpt"
    path.write_bytes(payload)
    with pytest.raises(ValueError, match="Empty or stub"):
        video_file_ai._inference_contract(path, ["outside"])


@pytest.mark.no_db
@pytest.mark.parametrize(
    "key,shape",
    [
        ("unknown.weight", (1, 672)),
        ("model.fc.weight", (1, 128)),
        ("model.classifier.1.weight", (2, 1792)),
    ],
)
def test_inference_rejects_unknown_architecture_or_output_count(
    tmp_path: Path, key: str, shape: tuple[int, int]
) -> None:
    from safetensors.numpy import save

    path = tmp_path / "RegNetX800MF.safetensors"
    path.write_bytes(save({key: np.zeros(shape)}))
    with pytest.raises(ValueError, match="classifier head|label count"):
        video_file_ai._inference_contract(path, ["outside"])


@pytest.mark.no_db
def test_legacy_fixture_requires_compatible_labels() -> None:
    labels = [
        "appendix",
        "blood",
        "ileocaecalvalve",
        "ileum",
        "low_quality",
        "instrument",
        "digital_chromo_endoscopy",
        "outside",
        "polyp",
        "water_jet",
        "wound",
    ]
    fixture = Path("tests/assets/colo_segmentation_RegNetX800MF_6.safetensors")
    network_labels, kwargs = video_file_ai._inference_contract(fixture, labels)
    assert kwargs["strict"] is True
    assert kwargs["model_type"] == "RegNetX800MF"
    mapping = video_file_ai._build_label_mapping(network_labels, labels)
    assert mapping["instrument"] == ["grasper", "needle", "snare"]
    assert mapping["digital_chromo_endoscopy"] == ["nbi"]
    with pytest.raises(ValueError, match="No model output"):
        video_file_ai._build_label_mapping(network_labels, [*labels, "bubbles"])


@pytest.mark.django_db
@pytest.mark.parametrize(
    "return_frame_scores,wrong_order", [(True, False), (False, False), (True, True)]
)
def test_predict_video_stream_returns_frame_scores_without_extracted_state(
    monkeypatch: MonkeyPatch,
    return_frame_scores: bool,
    wrong_order: bool,
) -> None:
    center = Center.objects.create(name=f"stream-predict-center-{uuid.uuid4().hex[:8]}")
    video = VideoFile.objects.create(
        center=center,
        raw_video_hash=f"stream-predict-video-{uuid.uuid4().hex}",
        fps=25.0,
        frame_count=13,
        width=2,
        height=1,
        meta={
            "source_timeline": VideoSourceTimelineEvidence(
                persisted_at=datetime.now(UTC),
                timestamp_mapping="ffprobe_pts",
                source=VideoArtifactProbe(
                    codec_name="synthetic",
                    pixel_format="rgb24",
                    width=2,
                    height=1,
                    size_bytes=1,
                    timeline=VideoTimelineContract(
                        fps_num=25,
                        fps_den=1,
                        frame_count=13,
                        duration_seconds=0.57,
                        variable_frame_rate=True,
                        time_base_num=1,
                        time_base_den=1000,
                    ),
                ),
            ).model_dump(mode="json")
        },
    )
    Frame.objects.bulk_create(
        [
            Frame(
                video=video,
                frame_number=index,
                presentation_timestamp=tick,
                timestamp=tick / 1000,
            )
            for index, tick in enumerate([*range(0, 480, 40), 530])
        ]
    )
    state = video.get_or_create_state()
    assert state.frames_extracted is False

    label_a = Label.objects.create(name=f"stream-label-a-{uuid.uuid4().hex[:8]}")
    label_b = Label.objects.create(name=f"stream-label-b-{uuid.uuid4().hex[:8]}")
    label_set = LabelSet.objects.create(
        name=f"stream-labels-{uuid.uuid4().hex[:8]}",
        version=1,
    )
    label_set.labels.add(label_a, label_b)
    model_meta = ModelMeta.objects.create(
        name=f"stream-meta-{uuid.uuid4().hex[:8]}",
        version="1",
        model=AiModel.objects.create(name=f"stream-model-{uuid.uuid4().hex[:8]}"),
        labelset=label_set,
        batchsize=2,
        num_workers=0,
    )
    cast(_WritableFieldFile, model_meta.weights).save(
        f"stream-weights-{uuid.uuid4().hex}.pt",
        ContentFile(b"x" * 4096),
        save=True,
    )

    def fake_get_crop_template(self: VideoFile) -> list[int]:
        return [0, 1, 0, 2]

    monkeypatch.setattr(VideoFile, "get_crop_template", fake_get_crop_template)
    monkeypatch.setattr(
        FakeModel, "labels", [label_a.name, label_b.name], raising=False
    )
    monkeypatch.setattr(
        "endoreg_db.utils.ai.MultiLabelClassificationNet",
        FakeMultilabelNet,
    )

    def fake_stream_predictions(
        *,
        video: VideoFile,
        model: object,
        classifier_config: object,
        crop_template: object,
        device: object,
        test_run: bool,
        n_test_frames: int,
        frame_source_file_type: str,
    ) -> tuple[list[list[float]], list[int], list[float], tuple[int, float] | None]:
        _ = model
        _ = crop_template
        _ = device
        _ = test_run
        _ = n_test_frames
        config_payload = AiPredictionConfigPayload.model_validate(
            cast(Any, classifier_config).model_dump(mode="python")
            if hasattr(classifier_config, "model_dump")
            else classifier_config
        )
        assert config_payload.labels == [label_a.name, label_b.name]
        assert video.pk == video.pk
        assert frame_source_file_type == "raw"
        return (
            [[0.1, 0.9], [0.8, 0.2]],
            [10, 11],
            [0.4, 0.44],
            (12, 0.53),
        )

    monkeypatch.setattr(
        video_file_ai,
        "_stream_predictions_from_video",
        fake_stream_predictions,
    )

    if wrong_order:
        from endoreg_db.models.metadata import VideoPredictionMeta

        monkeypatch.setattr(FakeModel, "labels", [label_b.name, label_a.name])
        with pytest.raises(RuntimeError, match="model construction failed") as exc:
            video.predict_video(model_meta=model_meta, frame_source_mode="stream")
        assert "label order" in str(exc.value.__cause__)
        assert not VideoPredictionMeta.objects.filter(
            video_file=video, model_meta=model_meta
        ).exists()
        return

    result = video.predict_video(
        model_meta=model_meta,
        return_frame_scores=return_frame_scores,
        smooth_window_size_s=0,
        frame_source_mode="stream",
    )

    if return_frame_scores:
        assert isinstance(result, VideoFrameScoreResult)
        assert result.labels == [label_a.name, label_b.name]
        assert result.frame_count == 2
        assert result.frame_numbers == [10, 11]
        assert result.timestamps == [0.4, 0.44]
        assert result.terminal_boundary == (12, 0.53)
    else:
        assert result == {label_a.name: [(11, 12)], label_b.name: [(10, 11)]}
    state.refresh_from_db()
    assert state.frames_extracted is False


def _stream_scores(
    monkeypatch: MonkeyPatch, limit: int, value: float
) -> tuple[list[list[float]], list[int], list[float], tuple[int, float] | None]:
    from endoreg_db.utils.frame_stream import FrameSample

    samples = [
        FrameSample(index, timestamp, np.zeros((2, 2, 3), dtype=np.uint8))
        for index, timestamp in enumerate((2.0, 2.1, 2.7))
    ]

    def frame_samples(*args: object, **kwargs: object) -> Iterator[FrameSample]:
        return iter(samples)

    monkeypatch.setattr(
        "endoreg_db.utils.frame_stream.iter_video_file_frame_samples",
        frame_samples,
    )
    config = AiPredictionConfigPayload(
        mean=(0.0, 0.0, 0.0),
        std=(1.0, 1.0, 1.0),
        size_x=2,
        size_y=2,
        batchsize=2,
        num_workers=0,
        activation=torch.nn.Identity(),
        labels=["finding"],
    )
    head = torch.nn.Linear(12, 1)
    torch.nn.init.constant_(head.bias, value)
    return video_file_ai._stream_predictions_from_video(
        video=VideoFile(),
        model=torch.nn.Sequential(torch.nn.Flatten(), head),
        classifier_config=config,
        crop_template=(0, 2, 0, 2),
        device="cpu",
        test_run=True,
        n_test_frames=limit,
        frame_source_file_type="raw",
    )


@pytest.mark.no_db
@pytest.mark.parametrize("value", [float("nan"), float("inf"), -0.1, 1.1])
def test_stream_rejects_bad_scores(monkeypatch: MonkeyPatch, value: float) -> None:
    with pytest.raises(ValueError, match="logits|probabilities"):
        _stream_scores(monkeypatch, 1, value)


@pytest.mark.no_db
@pytest.mark.parametrize("limit", [2, 3])
def test_stream_prediction_retains_only_observed_exclusive_boundary(
    monkeypatch: MonkeyPatch,
    limit: int,
) -> None:
    predictions, numbers, timestamps, boundary = _stream_scores(monkeypatch, limit, 0.0)
    assert len(predictions) == limit
    assert numbers == list(range(limit))
    assert timestamps == [2.0, 2.1, 2.7][:limit]
    assert boundary == ((2, 2.7) if limit == 2 else None)


@pytest.mark.parametrize("boundary", [(1, 0.6), (2, 0.4), (2, float("nan"))])
def test_score_timeline_rejects_invalid_observed_terminal_boundary(
    boundary: tuple[int, float],
    monkeypatch: MonkeyPatch,
) -> None:
    from endoreg_db.services.video_files import temporal_inference
    from endoreg_db.services.video_files.temporal_inference import (
        TemporalInferenceConfigError,
        _resolve_score_timeline,
    )

    def canonical_boundaries(video: VideoFile, count: int) -> tuple[float, ...]:
        assert video.frame_count == count == 2
        return (0.0, 0.4, 0.6)

    monkeypatch.setattr(
        temporal_inference, "prediction_frame_boundaries", canonical_boundaries
    )
    scores = VideoFrameScoreResult(
        labels=["finding"],
        frame_scores=np.ones((2, 1)),
        device="cpu",
        frame_count=2,
        frame_numbers=[0, 1],
        timestamps=[0.0, 0.4],
        terminal_boundary=boundary,
    )
    with pytest.raises(TemporalInferenceConfigError, match="terminal score boundary"):
        _resolve_score_timeline(VideoFile(frame_count=2), scores)
