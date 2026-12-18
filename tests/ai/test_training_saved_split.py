"""A saved split plan keeps its test videos fixed while the dataset grows."""

from __future__ import annotations

# pyright: reportPrivateUsage=false

from typing import Any, cast
from unittest.mock import patch
from uuid import uuid4

import pytest
import torch
from django.contrib.auth.models import User
from django.core.management import CommandError, call_command
from django.test import Client

from endoreg_db.models.administration.person.patient.patient import Patient
from endoreg_db.models.aidataset.ai_dataset_split_plan import AIDatasetSplitPlan
from endoreg_db.models.aidataset.aidataset import AIDataSet, AIModelTrainingRun
from endoreg_db.models.label.label_set import LabelSet
from endoreg_db.models.media.frame.frame import Frame
from endoreg_db.models.media.video.video_file import VideoFile
from endoreg_db.schemas.ai_dataset_splits import SplitSnapshot
from endoreg_db.utils.ai.model_training import trainer_gastronet_multilabel as trainer
from endoreg_db.utils.ai.model_training.config import TrainingConfig
from endoreg_db.utils.ai.model_training.saved_split import SavedSplit, load_saved_split

RUNS_URL = "/api/settings/application/model_training/runs/"


def _snapshot() -> SplitSnapshot:
    """Patient 1 is the test holdout. Patients 2 and 3 validate folds 0 and 1."""
    return SplitSnapshot.model_validate(
        {
            "config": {"name": "Fixed test", "k": 2, "test_percent": 30, "seed": 5},
            "patients": [
                {
                    "patient_id": patient,
                    "validation_fold": fold,
                    "videos": [
                        {
                            "video_id": patient * 10,
                            "center_id": 1,
                            "frame_ids": [],
                            "image_annotation_ids": [],
                            "segment_ids": [patient],
                        }
                    ],
                }
                for patient, fold in ((1, None), (2, 0), (3, 1))
            ],
        }
    )


def _saved(fold: int = 0) -> SavedSplit:
    return SavedSplit(plan_id=7, validation_fold=fold, snapshot=_snapshot())


def _data(videos: dict[int, int]) -> tuple[Any, dict[int, Frame]]:
    """One labelled frame per video, as ``{video_id: patient_id}``."""
    frames = {
        video * 100: Frame(
            pk=video * 100,
            video=VideoFile(
                pk=video, center_id=1, patient=Patient(pk=patient, center_id=1)
            ),
            frame_number=video,
            timestamp=1.0,
        )
        for video, patient in videos.items()
    }
    rows = [[1, 0] for _ in frames]
    masks = [[1, 1] for _ in frames]
    data = trainer._PreparedTrainingData(
        dataset=AIDataSet(),
        image_paths=[f"{key}.jpg" for key in frames],
        label_vectors=cast(Any, [list(row) for row in rows]),
        label_masks=masks,
        labels=[],
        labelset=LabelSet(),
        frame_ids=list(frames),
        video_ids=list(videos),
        kept_indices=[0, 1],
        labels_arr=rows,
        masks_arr=masks,
        labels_tensor=torch.tensor(rows, dtype=torch.float32),
        masks_tensor=torch.tensor(masks, dtype=torch.float32),
    )
    return data, frames


def _run(videos: dict[int, int], config: TrainingConfig) -> tuple[Any, dict[str, Any]]:
    data, frames = _data(videos)

    def in_bulk(ids: list[int]) -> dict[int, Frame]:
        return {key: frames[key] for key in ids}

    with (
        patch.object(Frame.objects, "select_related") as query,
        patch.object(trainer, "load_saved_split", return_value=_saved()),
    ):
        query.return_value.only.return_value.in_bulk.side_effect = in_bulk
        data, saved = trainer._apply_saved_split(data, config)
        loaders = trainer._build_training_loaders(data, config, saved)
    return loaders, trainer._split_provenance(data, loaders.split, config)


@pytest.mark.no_db
def test_added_data_leaves_the_test_set_unchanged() -> None:
    config = TrainingConfig(dataset_id=1, split_plan_id=7)
    original = {10: 1, 20: 2, 30: 3}
    before, evidence_before = _run(original, config)
    # Video 11 is new footage of the test patient. Patients 4 to 9 are new.
    after, evidence_after = _run(
        {**original, 11: 1, 21: 2, **{p * 10: p for p in range(4, 10)}}, config
    )

    assert before.test.dataset.frame_ids == after.test.dataset.frame_ids == [1000]
    assert evidence_before["test_set_sha256"] == evidence_after["test_set_sha256"]
    used = [
        frame
        for loader in (after.train, after.validation, after.test)
        for frame in loader.dataset.frame_ids
    ]
    assert 1100 not in used
    assert after.validation.dataset.frame_ids == [2000, 2100]
    assert after.train.dataset.frame_ids == [3000, *(p * 1000 for p in range(4, 10))]
    assert evidence_after["split_policy"] == "saved_patient_plan_v1"
    assert evidence_after["split_plan_id"] == 7
    assert evidence_after["split_seed"] == 5


@pytest.mark.no_db
def test_changed_test_labels_change_the_digest() -> None:
    data, _ = _data({10: 1, 20: 2})
    split = trainer._PatientSplit((1, 2), {1000: "test", 2000: "train"})
    original = trainer._test_set_sha256(data, split)
    data.labels_arr[1] = [0, 1]
    assert trainer._test_set_sha256(data, split) == original
    data.labels_arr[0] = [0, 1]
    assert trainer._test_set_sha256(data, split) != original


@pytest.mark.no_db
def test_fold_selects_the_validation_patients() -> None:
    videos, patients = [10, 20, 30], [1, 2, 3]
    assert _saved(0).partitions(videos, patients) == ["test", "validation", "train"]
    assert _saved(1).partitions(videos, patients) == ["test", "train", "validation"]


@pytest.mark.no_db
def test_relinked_saved_video_stops_the_run() -> None:
    with pytest.raises(ValueError, match="Patient links changed"):
        _saved().partitions([10, 20], [4, 2])


@pytest.mark.no_db
def test_absent_test_videos_are_counted() -> None:
    assert _saved().missing_test_videos([20, 30]) == 1
    assert _saved().missing_test_videos([10, 20]) == 0


@pytest.mark.no_db
@pytest.mark.parametrize(
    ("plan", "fold"), [(0, None), (-1, None), (True, None), (None, 0), (7, -1)]
)
def test_config_rejects_invalid_selection(plan: Any, fold: Any) -> None:
    with pytest.raises(ValueError, match="split_plan_id|validation_fold"):
        TrainingConfig(dataset_id=1, split_plan_id=plan, validation_fold=fold)


def _dataset() -> AIDataSet:
    return AIDataSet.objects.create(
        name=f"saved-split-{uuid4().hex[:8]}",
        dataset_type=AIDataSet.DATASET_TYPE_IMAGE,
        ai_model_type=AIDataSet.AI_MODEL_TYPE_IMAGE_MULTILABEL,
    )


def _plan(dataset: AIDataSet) -> AIDatasetSplitPlan:
    return AIDatasetSplitPlan.objects.create(
        dataset=dataset,
        created_by=User.objects.create_user(username=f"split-{uuid4().hex[:8]}"),
        snapshot=_snapshot().model_dump(mode="json"),
    )


@pytest.mark.django_db
def test_plan_must_belong_to_the_dataset_and_contain_the_fold() -> None:
    dataset = _dataset()
    plan = _plan(dataset)
    loaded = load_saved_split(
        split_plan_id=plan.pk, validation_fold=None, dataset_id=dataset.pk
    )
    assert (loaded.plan_id, loaded.validation_fold) == (plan.pk, 0)
    with pytest.raises(ValueError, match="not found for this dataset"):
        load_saved_split(
            split_plan_id=plan.pk, validation_fold=0, dataset_id=_dataset().pk
        )
    with pytest.raises(ValueError, match="below the plan's 2 folds"):
        load_saved_split(
            split_plan_id=plan.pk, validation_fold=2, dataset_id=dataset.pk
        )


@pytest.mark.django_db
def test_api_stores_the_selected_plan(client: Client) -> None:
    dataset = _dataset()
    plan = _plan(dataset)
    launch = (
        "endoreg_db.views.misc.application_settings_model_training"
        "._launch_model_training_run"
    )
    with patch(launch):
        for selection, expected in (
            ({}, {}),
            (
                {"split_plan_id": plan.pk},
                {"split_plan_id": plan.pk, "validation_fold": 0},
            ),
        ):
            response = client.post(
                RUNS_URL,
                data={"dataset_id": dataset.pk, **selection},
                content_type="application/json",
            )
            assert response.status_code == 202, response.content
            run = AIModelTrainingRun.objects.get(run_id=response.json()["run_id"])
            stored = {
                key: value
                for key, value in run.command_kwargs.items()
                if key in {"split_plan_id", "validation_fold"}
            }
            assert stored == expected


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("selection", "field"),
    [
        ({"split_plan_id": "7"}, "split_plan_id"),
        ({"split_plan_id": 999999}, "split_plan_id"),
        ({"validation_fold": 1}, "validation_fold"),
    ],
)
def test_api_rejects_invalid_selection(
    client: Client, selection: dict[str, object], field: str
) -> None:
    response = client.post(
        RUNS_URL,
        data={"dataset_id": _dataset().pk, **selection},
        content_type="application/json",
    )
    assert response.status_code == 400
    assert field in response.json()["errors"]
    assert not AIModelTrainingRun.objects.exists()


@pytest.mark.django_db
def test_command_passes_the_selection_to_the_trainer() -> None:
    dataset = _dataset()
    target = (
        "endoreg_db.management.commands.train_image_multilabel_model"
        ".train_gastronet_multilabel"
    )
    with patch(target, side_effect=CommandError("stop before training")) as train:
        with pytest.raises(CommandError, match="stop before training"):
            call_command(
                "train_image_multilabel_model",
                dataset_id=dataset.pk,
                split_plan_id=7,
                validation_fold=1,
            )
    config = train.call_args.args[0]
    assert (config.split_plan_id, config.validation_fold) == (7, 1)
    with pytest.raises(CommandError, match="requires split_plan_id"):
        call_command(
            "train_image_multilabel_model", dataset_id=dataset.pk, validation_fold=1
        )
