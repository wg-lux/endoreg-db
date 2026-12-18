# endoreg_db/utils/ai/model_training/saved_split.py
"""Train against a saved patient split so the test videos survive dataset growth."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

from endoreg_db.models.aidataset.ai_dataset_split_plan import AIDatasetSplitPlan
from endoreg_db.schemas.ai_dataset_splits import SplitSnapshot


class Partition(StrEnum):
    TRAIN = "train"
    VALIDATION = "validation"
    TEST = "test"


def validate_split_selection(
    split_plan_id: object, validation_fold: object
) -> dict[str, str]:
    """Return errors by field. Both values are optional, but a fold needs a plan."""
    errors: dict[str, str] = {}
    if split_plan_id is not None and (
        type(split_plan_id) is not int or split_plan_id <= 0
    ):
        errors["split_plan_id"] = "split_plan_id must be a positive integer."
    if validation_fold is not None:
        if type(validation_fold) is not int or validation_fold < 0:
            errors["validation_fold"] = "validation_fold must be an integer >= 0."
        elif split_plan_id is None:
            errors["validation_fold"] = "validation_fold requires split_plan_id."
    return errors


@dataclass(frozen=True)
class SavedSplit:
    plan_id: int
    validation_fold: int
    snapshot: SplitSnapshot

    def partitions(
        self, video_ids: Sequence[int], patient_ids: Sequence[int]
    ) -> list[Partition | None]:
        """Assign each sample. None marks later videos of test patients.

        Those videos would leak a test patient into training or change the test
        set, so they take no part in the run. Patients added after the plan was
        saved can only join training.
        """
        folds = {p.patient_id: p.validation_fold for p in self.snapshot.patients}
        owners = {
            video.video_id: patient.patient_id
            for patient in self.snapshot.patients
            for video in patient.videos
        }
        assigned: list[Partition | None] = []
        for video_id, patient_id in zip(video_ids, patient_ids, strict=True):
            if owners.get(video_id, patient_id) != patient_id:
                raise ValueError(
                    "Patient links changed since the split plan was saved. "
                    "Review them and create a new split plan."
                )
            if patient_id not in folds:
                assigned.append(Partition.TRAIN)
            elif folds[patient_id] is None:
                assigned.append(Partition.TEST if video_id in owners else None)
            elif folds[patient_id] == self.validation_fold:
                assigned.append(Partition.VALIDATION)
            else:
                assigned.append(Partition.TRAIN)
        return assigned

    def missing_test_videos(self, video_ids: Sequence[int]) -> int:
        """Count saved test videos without a sample in this run."""
        expected = {
            video.video_id
            for patient in self.snapshot.patients
            if patient.validation_fold is None
            for video in patient.videos
        }
        return len(expected.difference(video_ids))


def load_saved_split(
    *, split_plan_id: int, validation_fold: int | None, dataset_id: int
) -> SavedSplit:
    """Load a plan of this dataset. The first fold validates unless one is chosen."""
    plan = AIDatasetSplitPlan.objects.filter(
        pk=split_plan_id, dataset_id=dataset_id
    ).first()
    if plan is None:
        raise ValueError("Split plan not found for this dataset.")
    snapshot = SplitSnapshot.model_validate(plan.snapshot)
    fold = validation_fold or 0
    if fold >= snapshot.config.k:
        raise ValueError(
            f"validation_fold must be below the plan's {snapshot.config.k} folds."
        )
    return SavedSplit(plan_id=plan.pk, validation_fold=fold, snapshot=snapshot)


__all__ = ["Partition", "SavedSplit", "load_saved_split", "validate_split_selection"]
