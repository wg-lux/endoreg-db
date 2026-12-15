from __future__ import annotations

from pathlib import Path
from typing import cast

import pytest

pytestmark = pytest.mark.no_db


def _save_checkpoint(payload: object, path: Path) -> None:
    import torch

    torch.save(payload, path)  # pyright: ignore[reportUnknownMemberType]


def test_safetensors_loader_rejects_positional_constructor_arguments(
    tmp_path: Path,
) -> None:
    # Imported here: the module pulls in transformers and torch, which every
    # xdist process would otherwise load while collecting the suite.
    from endoreg_db.utils.ai.multilabel_classification_net import (
        MultiLabelClassificationNet,
    )

    checkpoint_path = tmp_path / "model.safetensors"

    with pytest.raises(
        TypeError,
        match="Positional model arguments are not supported",
    ):
        MultiLabelClassificationNet.load_from_checkpoint(
            checkpoint_path,
            ["outside"],
            labels=["outside"],
        )


def test_lightning_checkpoint_loads_with_restricted_unpickler(tmp_path: Path) -> None:
    import pytorch_lightning as pl

    from endoreg_db.utils.ai.multilabel_classification_net import (
        MultiLabelBackboneName,
        MultiLabelClassificationNet,
    )

    model = MultiLabelClassificationNet(
        labels=["outside", "polyp"],
        model_type=MultiLabelBackboneName.REGNET_X_800MF,
    )
    trainer = pl.Trainer(
        accelerator="cpu",
        logger=False,
        enable_checkpointing=False,
        enable_progress_bar=False,
    )
    # A checkpoint must not select a constructor or trigger pretrained downloads.
    hparams = cast(dict[str, object], getattr(model, "hparams"))
    hparams["_instantiator"] = "missing_constructor.build"
    hparams["load_imagenet_weights"] = True
    trainer.strategy.connect(model)
    checkpoint_path = tmp_path / "model.ckpt"
    trainer.save_checkpoint(checkpoint_path)

    loaded = MultiLabelClassificationNet.load_from_checkpoint(
        checkpoint_path, map_location="cpu"
    )

    assert getattr(loaded, "hparams")["load_imagenet_weights"] is False
    assert loaded.labels == ["outside", "polyp"]
    assert loaded.model_type == MultiLabelBackboneName.REGNET_X_800MF.value


@pytest.mark.parametrize("gastro", [False, True])
def test_checkpoint_rejects_unexpected_pickled_objects(
    tmp_path: Path,
    gastro: bool,
) -> None:
    import os
    import pickle

    from endoreg_db.utils.ai.multilabel_classification_net import (
        MultiLabelClassificationNet,
    )

    class Payload:
        def __reduce__(self) -> tuple[object, tuple[str]]:
            return os.getenv, ("HOME",)

    checkpoint_path = tmp_path / "untrusted.ckpt"
    _save_checkpoint({"state_dict": {}, "payload": Payload()}, checkpoint_path)

    from endoreg_db.utils.ai.model_training.model_backbones import (
        create_multilabel_model,
    )

    with pytest.raises(pickle.UnpicklingError):
        if gastro:
            create_multilabel_model("gastro_rn50", 2, checkpoint_path)
        else:
            MultiLabelClassificationNet.load_from_checkpoint(
                checkpoint_path, map_location="cpu"
            )


@pytest.mark.parametrize("override", [False, None])
def test_lightning_refuses_unrestricted_loading(
    tmp_path: Path, override: bool | None
) -> None:
    from endoreg_db.utils.ai.multilabel_classification_net import (
        MultiLabelClassificationNet,
    )

    with pytest.raises(ValueError, match="weights_only=True"):
        MultiLabelClassificationNet.load_from_checkpoint(
            tmp_path / "model.ckpt", weights_only=override
        )


def test_checkpoint_rejects_vulnerable_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    import torch

    from endoreg_db.utils.ai.checkpoint import restricted_checkpoint

    monkeypatch.setattr(torch, "__version__", "2.5.1+cu124")
    with pytest.raises(RuntimeError, match="PyTorch >= 2.6.0"), restricted_checkpoint():
        pytest.fail("Unsafe runtime accepted")


@pytest.mark.parametrize("wrapped", [False, True])
def test_gastronet_loads_named_weights(tmp_path: Path, wrapped: bool) -> None:
    import torch

    from endoreg_db.utils.ai.model_training.model_backbones import (
        create_multilabel_model,
    )

    from torchvision.models import resnet50  # pyright: ignore[reportMissingTypeStubs]

    path = tmp_path / "model.pth"
    original = resnet50(weights=None, num_classes=3)
    state = {
        f"module.backbone.{name}": tensor
        for name, tensor in original.state_dict().items()
        if wrapped or not name.startswith("fc.")
    }
    _save_checkpoint({"state_dict": state} if wrapped else state, path)
    model = create_multilabel_model("gastro_rn50", 2, path)
    assert torch.equal(model.state_dict()["backbone.0.weight"], original.conv1.weight)
    assert model.classifier.out_features == 2


@pytest.mark.parametrize(
    "state", [None, {}, {"conv1.weight": "invalid"}, {"state_dict": []}]
)
def test_gastronet_rejects_invalid_weights(tmp_path: Path, state: object) -> None:

    from endoreg_db.utils.ai.model_training.model_backbones import (
        create_multilabel_model,
    )

    path = tmp_path / "model.pth"
    _save_checkpoint(state, path)
    with pytest.raises(ValueError, match="GastroNet"):
        create_multilabel_model("gastro_rn50", 2, path)


def test_gastronet_requires_configured_checkpoint(tmp_path: Path) -> None:
    from endoreg_db.utils.ai.model_training.model_backbones import (
        create_multilabel_model,
    )

    with pytest.raises(FileNotFoundError):
        create_multilabel_model("gastro_rn50", 2, tmp_path / "missing.pth")


@pytest.mark.parametrize("suffix", [".ckpt", ".safetensors"])
@pytest.mark.parametrize("strict", [False, None])
def test_checkpoint_rejects_non_strict_loading(
    tmp_path: Path, suffix: str, strict: bool | None
) -> None:
    from endoreg_db.utils.ai.multilabel_classification_net import (
        MultiLabelClassificationNet,
    )

    with pytest.raises(ValueError, match="strict=True"):
        MultiLabelClassificationNet.load_from_checkpoint(
            tmp_path / f"model{suffix}", strict=strict
        )


def test_checkpoint_rejects_positional_strict_override(tmp_path: Path) -> None:
    from endoreg_db.utils.ai.multilabel_classification_net import (
        MultiLabelClassificationNet,
    )

    with pytest.raises(TypeError, match="keyword"):
        MultiLabelClassificationNet.load_from_checkpoint(
            tmp_path / "model.ckpt", "cpu", None, False
        )


@pytest.mark.parametrize("extra", [None, "module.conv1.weight", "fc.unexpected"])
def test_gastronet_rejects_partial_or_ambiguous_weights(
    tmp_path: Path, extra: str | None
) -> None:
    import torch

    from endoreg_db.utils.ai.model_training.model_backbones import (
        create_multilabel_model,
    )

    path = tmp_path / "model.pth"
    state = {"conv1.weight": torch.ones(64, 3, 7, 7)}
    if extra:
        state[extra] = state["conv1.weight"]
    _save_checkpoint(state, path)
    with pytest.raises(ValueError, match="Duplicate|missing"):
        create_multilabel_model("gastro_rn50", 2, path)


def test_legacy_regnet_safetensors_loads_complete_state() -> None:
    import torch

    from endoreg_db.services.video_files._ai import LEGACY_CLASS_LABELS
    from endoreg_db.utils.ai.multilabel_classification_net import (
        MultiLabelClassificationNet,
        load_safe_tensors,
    )

    path = (
        Path(__file__).parents[1]
        / "assets"
        / "colo_segmentation_RegNetX800MF_6.safetensors"
    )
    loaded = MultiLabelClassificationNet.load_from_checkpoint(
        path,
        labels=LEGACY_CLASS_LABELS,
        model_type="RegNetX800MF",
    )
    restored = loaded.state_dict()
    expected = load_safe_tensors(path)
    assert expected.keys() == restored.keys()
    assert all(torch.equal(value, restored[key]) for key, value in expected.items())


@pytest.mark.parametrize("defect", ["missing", "extra", "shape", "dtype", "nan"])
def test_strict_model_state_contract(defect: str) -> None:
    import torch

    from endoreg_db.utils.ai.model_training.model_backbones import validate_model_state

    model = torch.nn.BatchNorm1d(2)
    state = model.state_dict()
    if defect == "missing":
        del state["num_batches_tracked"]
    elif defect == "extra":
        state["extra"] = torch.ones(2)
    elif defect == "shape":
        state["weight"] = torch.ones(3)
    elif defect == "dtype":
        state["weight"] = torch.ones(2, dtype=torch.int64)
    else:
        state["weight"] = torch.full((2,), float("nan"))
    with pytest.raises(ValueError, match="Incompatible|Non-finite"):
        validate_model_state(model, state)


def test_lightning_validation_epochs_are_isolated() -> None:
    import pytorch_lightning as pl
    import torch
    from torch.utils.data import DataLoader, TensorDataset

    from endoreg_db.utils.ai.multilabel_classification_net import (
        MultiLabelBackboneName,
        MultiLabelClassificationNet,
    )

    model = MultiLabelClassificationNet(
        labels=["outside", "polyp"],
        model_type=MultiLabelBackboneName.REGNET_X_800MF,
    )
    model.on_validation_epoch_end()
    # Make both predictions positive independently of initialization.
    model.state_dict()["model.fc.weight"].zero_()
    model.state_dict()["model.fc.bias"].fill_(1)
    trainer = pl.Trainer(
        accelerator="cpu",
        logger=False,
        enable_checkpointing=False,
        enable_progress_bar=False,
    )
    images = torch.zeros(2, 3, 32, 32)
    for target in (1.0, 0.0):
        dataset = TensorDataset(images, torch.full((2, 2), target))
        metrics = trainer.validate(
            model, dataloaders=DataLoader(dataset, batch_size=2), verbose=False
        )
        assert metrics[0]["val/micro/f1"] == target
        assert not model.val_preds and not model.val_targets


def test_safetensors_rejects_missing_architecture_and_incomplete_state(
    tmp_path: Path,
) -> None:
    import torch
    from safetensors.torch import save_file  # pyright: ignore[reportUnknownVariableType]
    from endoreg_db.utils.ai.multilabel_classification_net import (
        MultiLabelClassificationNet,
    )

    path = tmp_path / "partial.safetensors"
    save_file({"model.fc.bias": torch.zeros(2)}, str(path))
    labels = ["outside", "polyp"]
    with pytest.raises(ValueError, match="model_type"):
        MultiLabelClassificationNet.load_from_checkpoint(path, labels=labels)
    with pytest.raises(ValueError, match="missing"):
        MultiLabelClassificationNet.load_from_checkpoint(
            path, labels=labels, model_type="RegNetX800MF"
        )
