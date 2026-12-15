from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import torch
from django.test import override_settings

from endoreg_db.utils.ai.model_training.losses import (
    EpochLoss,
    compute_class_weights,
    focal_loss_with_mask,
)
from endoreg_db.utils.ai.model_training.metrics import compute_metrics
from endoreg_db.utils.ai.model_training.model_backbones import create_multilabel_model
from endoreg_db.utils.ai.model_training.trainer_gastronet_multilabel import (
    yield_to_foreground,
    filter_labels_by_labelset_version,
    groupwise_split_indices_by_video,
)


pytestmark = pytest.mark.no_db


class _LabelSetQuery:
    def __init__(self, versions: set[int]) -> None:
        self._versions = versions

    def filter(self, **kwargs: Any) -> "_LabelSetVersionQuery":
        return _LabelSetVersionQuery(
            version=kwargs.get("version"),
            versions=self._versions,
        )


@dataclass
class _LabelSetVersionQuery:
    version: int | None
    versions: set[int]

    def exists(self) -> bool:
        return self.version in self.versions


@dataclass
class _LabelStub:
    name: str
    label_sets: _LabelSetQuery


def test_groupwise_split_by_video_keeps_groups_intact() -> None:
    train, val, test = groupwise_split_indices_by_video(
        frame_ids=[10, 11, 12, 13],
        video_ids=[1, 1, 2, 3],
        val_split=0.25,
        test_split=0.25,
        seed=7,
    )

    assert set(train).issubset({0, 1, 2, 3})
    assert set(val).issubset({0, 1, 2, 3})
    assert set(test).issubset({0, 1, 2, 3})
    assert set(train).union(val, test) == {0, 1, 2, 3}

    assignments: dict[int, str] = {}
    for index in [0, 1, 2, 3]:
        if index in train:
            assignments[index] = "train"
        elif index in val:
            assignments[index] = "val"
        else:
            assignments[index] = "test"

    video_for_index: dict[int, int] = {0: 1, 1: 1, 2: 2, 3: 3}
    for video_id in set(video_for_index.values()):
        video_sets = {
            assignments[index]
            for index, row_video_id in video_for_index.items()
            if row_video_id == video_id
        }
        assert len(video_sets) == 1


def test_filter_labels_by_labelset_version_filters_matching_labels() -> None:
    labels = [
        _LabelStub(name="target-a", label_sets=_LabelSetQuery({1})),
        _LabelStub(name="missing", label_sets=_LabelSetQuery({2})),
        _LabelStub(name="target-b", label_sets=_LabelSetQuery({1})),
    ]
    label_vectors = [
        [1, 0, 0],
        [0, 1, 1],
        [1, 1, 1],
    ]
    label_masks = [
        [1, 1, 1],
        [1, 1, 1],
        [1, 1, 1],
    ]

    filtered_vectors, filtered_masks, filtered_labels, kept_indices = (
        filter_labels_by_labelset_version(
            labels=labels,
            label_vectors=label_vectors,
            label_masks=label_masks,
            target_version=1,
        )
    )

    # 1. Kept indices are the 1st and 3rd labels
    assert kept_indices == [0, 2]

    # 2. Filtered labels contain only the matching label objects
    assert len(filtered_labels) == 2
    assert filtered_labels[0].name == "target-a"
    assert filtered_labels[1].name == "target-b"

    # 3. Vectors keep ALL 3 rows, but filter out the middle column
    assert filtered_vectors == [
        [1, 0],  # From [1, 0, 0]
        [0, 1],  # From [0, 1, 1]
        [1, 1],  # From [1, 1, 1]
    ]

    # 4. Masks also keep ALL 3 rows, filtering out the middle column
    assert filtered_masks == [
        [1, 1],  # From [1, 1, 1]
        [1, 1],  # From [1, 1, 1]
        [1, 1],  # From [1, 1, 1]
    ]


def test_filter_labels_by_labelset_version_raises_for_empty_selection() -> None:
    labels = [_LabelStub(name="mismatch", label_sets=_LabelSetQuery({3}))]
    with pytest.raises(ValueError):
        filter_labels_by_labelset_version(
            labels=labels,
            label_vectors=[[1]],
            label_masks=[[1]],
            target_version=1,
        )


def test_compute_class_weights_normalizes_to_unit_mean() -> None:
    labels = torch.tensor(
        [
            [1.0, 0.0],
            [1.0, 1.0],
            [0.0, 1.0],
        ],
        dtype=torch.float32,
    )
    masks = torch.tensor(
        [
            [1.0, 1.0],
            [1.0, 0.0],
            [1.0, 1.0],
        ],
        dtype=torch.float32,
    )

    weights = compute_class_weights(labels=labels, masks=masks, eps=1e-6)

    assert weights.shape == torch.Size([2])
    assert torch.isclose(weights.mean(), torch.tensor(1.0), atol=1e-5)


def test_focal_loss_with_mask_applies_masks() -> None:
    logits = torch.tensor([[0.2, -1.0, 0.1]], dtype=torch.float32)
    targets = torch.tensor([[1.0, 0.0, 1.0]], dtype=torch.float32)
    masks = torch.tensor([[1.0, 1.0, 0.0]], dtype=torch.float32)

    loss = focal_loss_with_mask(
        logits=logits,
        targets=targets,
        masks=masks,
        class_weights=None,
        alpha=0.25,
        gamma=2.0,
    )

    assert loss.item() >= 0.0
    assert torch.isfinite(loss)


def test_create_multilabel_model_invalid_backbone_name() -> None:
    with pytest.raises(ValueError):
        create_multilabel_model(
            backbone_name="definitely_unknown",
            num_labels=4,
            backbone_checkpoint=None,
            freeze_backbone=True,
        )


def test_training_yields_only_during_foreground_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delays: list[float] = []
    monkeypatch.setattr("time.sleep", delays.append)
    with override_settings(LX_ANNOTATE_REQUEST_THROTTLE_DIRECTORY=tmp_path):
        yield_to_foreground()
        marker = tmp_path / "foreground"
        marker.touch()
        yield_to_foreground()
        marker.unlink()
        yield_to_foreground()
    with override_settings(LX_ANNOTATE_REQUEST_THROTTLE_DIRECTORY=None):
        yield_to_foreground()
    assert delays == [0.5]


def test_unknown_labels_do_not_inflate_accuracy() -> None:
    metrics = compute_metrics(
        logits=torch.tensor([[-2.0, 2.0, -2.0, 2.0]]),
        targets=torch.tensor([[0.0, 0.0, 1.0, 1.0]]),
        masks=torch.tensor([[1.0, 1.0, 0.0, 0.0]]),
    )
    assert metrics["tn"] == metrics["fp"] == 1
    assert metrics["tp"] == metrics["fn"] == 0
    assert abs(metrics["accuracy"] - 0.5) < 1e-6
    assert metrics["per_label"][2]["recall"] is None


def test_split_membership_is_independent_of_row_order() -> None:
    def assignments(frames: list[int]) -> list[set[int]]:
        splits = groupwise_split_indices_by_video(
            frames, [frame // 10 for frame in frames], 0.25, 0.25, seed=7
        )
        return [{frames[i] for i in indices} for indices in splits]

    frames = [11, 12, 21, 31, 41]
    assert assignments(frames) == assignments(frames[::-1])


@pytest.mark.parametrize(
    "logit,target,mask,threshold",
    [
        (float("nan"), 1, 1, 0.5),
        (float("inf"), 1, 1, 0.5),
        (1, 0.5, 1, 0.5),
        (1, 1, 0.5, 0.5),
        (1, 1, 0, 0.5),
        (1, 1, 1, float("nan")),
        (1, 1, 1, 1.1),
        (1, 1, 1, True),
    ],
)
def test_metrics_reject_invalid_evidence(
    logit: float, target: float, mask: float, threshold: float
) -> None:
    with pytest.raises(ValueError):
        compute_metrics(
            torch.tensor([[logit]]),
            torch.tensor([[target]]),
            torch.tensor([[mask]]),
            threshold,
        )


def test_metrics_reject_broadcasting() -> None:
    with pytest.raises(ValueError, match="aligned"):
        compute_metrics(torch.ones(2, 2), torch.ones(2, 1), torch.ones(2, 2))


def test_efficientnet_requires_a_linear_head() -> None:
    from endoreg_db.utils.ai.model_training.model_backbones import (
        efficientnet_input_features,
    )

    classifier = torch.nn.Sequential(torch.nn.Dropout(), torch.nn.Linear(8, 2))
    assert efficientnet_input_features(classifier) == 8
    with pytest.raises(TypeError, match="linear"):
        efficientnet_input_features(
            torch.nn.Sequential(torch.nn.Dropout(), torch.nn.Identity())
        )


def test_weight_normalization_excludes_classes_without_known_positives() -> None:
    labels = torch.tensor([[1, 0, 0, 1], [1, 1, 0, float("nan")]])
    masks = torch.tensor([[1, 1, 1, 0], [1, 1, 1, 0]])
    weights = compute_class_weights(labels, masks)
    assert torch.allclose(weights, torch.tensor([2 / 3, 4 / 3, 0, 0]))


@pytest.mark.parametrize(
    "labels,masks",
    [
        ([[0, 1]], [[1, 0]]),
        ([[1]], [[0]]),
        ([[1, 0]], [[1]]),
        ([[1]], [[0.5]]),
        ([[float("nan")]], [[1]]),
        ([[2]], [[1]]),
    ],
)
def test_weights_require_valid_positive_support(
    labels: list[list[float]], masks: list[list[float]]
) -> None:
    with pytest.raises(ValueError):
        compute_class_weights(torch.tensor(labels), torch.tensor(masks))


def test_epoch_loss_matches_single_batch_for_unequal_masks_and_batch_sizes() -> None:
    logits = torch.tensor([[0.0, 1.0, -1.0], [1.0, -1.0, 0.0], [2.0, 2.0, 2.0]])
    targets = torch.tensor([[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 1.0, 0.0]])
    masks = torch.tensor([[1.0, 1.0, 1.0], [1.0, 1.0, 0.0], [1.0, 0.0, 1.0]])
    weights = compute_class_weights(targets, masks)
    expected = focal_loss_with_mask(
        logits[:, :2], targets[:, :2], masks[:, :2], weights[:2]
    )
    epoch = EpochLoss()
    for rows in (slice(0, 2), slice(2, 3)):
        loss = focal_loss_with_mask(logits[rows], targets[rows], masks[rows], weights)
        assert epoch.add(loss, masks[rows], weights)
    assert torch.isclose(torch.tensor(epoch.mean()), expected)


def test_unsupported_labels_have_no_gradient_or_epoch_support() -> None:
    logits = torch.zeros(1, 2, requires_grad=True)
    masks = torch.tensor([[0.0, 1.0]])
    weights = torch.tensor([1.0, 0.0])
    loss = focal_loss_with_mask(logits, torch.ones_like(logits), masks, weights)
    (gradient,) = torch.autograd.grad(loss, logits)
    assert not gradient.any()
    epoch = EpochLoss()
    assert not epoch.add(loss, masks, weights)
    with pytest.raises(ValueError, match="no known targets"):
        epoch.mean()


def test_nonfinite_loss_cannot_be_aggregated() -> None:
    with pytest.raises(ValueError, match="finite"):
        EpochLoss().add(torch.tensor(float("nan")), torch.ones(1, 1), None)


def test_probability_equal_to_threshold_is_negative() -> None:
    result = compute_metrics(
        torch.tensor([[0.0, 0.01]]),
        torch.tensor([[0.0, 1.0]]),
        torch.ones(1, 2),
        threshold=0.5,
    )
    assert result["tn"] == result["tp"] == 1
    assert result["fp"] == result["fn"] == 0
