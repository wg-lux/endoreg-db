# endoreg_db/utils/ai/model_training/model_backbones.py

from __future__ import annotations

from pathlib import Path
from typing import Optional, cast

import torch
from torch import nn

from ..checkpoint import restricted_checkpoint


class MultiLabelBackboneHead(nn.Module):
    """
    Generic 'backbone + linear head' model for multi-label classification.

    - backbone: a CNN feature extractor that outputs [B, F, 1, 1] or [B, F]
    - classifier: nn.Linear(F, num_labels)
    """

    def __init__(
        self,
        backbone: nn.Module,
        in_features: int,
        num_labels: int,
        freeze_backbone: bool = True,
    ):
        super().__init__()  # pyright: ignore[reportUnknownMemberType]
        self.backbone = backbone
        self.classifier = nn.Linear(in_features, num_labels)

        if freeze_backbone:
            for p in self.backbone.parameters():
                p.requires_grad = False

    def forward(self, x: torch.Tensor) -> torch.Tensor:
        feats = self.backbone(x)
        # If backbone outputs [B, F, 1, 1], flatten spatial dims
        if feats.ndim == 4:
            feats = feats.flatten(1)
        return self.classifier(feats)


def validate_model_state(model: nn.Module, state: object) -> None:
    # BatchNorm can silently synthesize missing counters even under strict=True.
    if not isinstance(state, dict):
        raise ValueError("Expected a model state dictionary")
    tensors = cast(dict[str, object], state)
    expected = model.state_dict()
    if expected.keys() != tensors.keys():
        raise ValueError(
            f"Incompatible model weights: {len(expected.keys() - tensors.keys())} missing, "
            f"{len(tensors.keys() - expected.keys())} unexpected"
        )
    for name, reference in expected.items():
        value = tensors[name]
        if not isinstance(value, torch.Tensor) or value.shape != reference.shape:
            raise ValueError(f"Incompatible tensor for {name}")
        if value.dtype != reference.dtype:
            raise ValueError(f"Incompatible tensor type for {name}")
        if not torch.isfinite(value).all():
            raise ValueError(f"Non-finite weights for {name}")


def _build_resnet50_backbone(
    weights: Optional[str],
    checkpoint: Optional[Path],
) -> tuple[nn.Module, int]:
    """
    Helper that returns:
      - backbone: ResNet50 without the final fc
      - in_features: feature dimension (2048)
    """
    from torchvision.models import (  # pyright: ignore[reportMissingTypeStubs]
        ResNet50_Weights,
        resnet50,
    )

    if weights == "imagenet":
        base = resnet50(weights=ResNet50_Weights.IMAGENET1K_V1)
    else:
        base = resnet50(weights=None)

    in_features = int(base.fc.in_features)

    # Optional: load GastroNet checkpoint
    if checkpoint is not None:
        with restricted_checkpoint():
            raw_state: object = torch.load(  # pyright: ignore[reportUnknownMemberType]
                checkpoint, map_location="cpu", weights_only=True
            )
        if not isinstance(raw_state, dict):
            raise ValueError("Expected a GastroNet state dictionary")
        payload = cast(dict[str, object], raw_state)
        state = payload.get("state_dict", payload)
        if not isinstance(state, dict) or not state:
            raise ValueError("Expected a non-empty GastroNet state dictionary")
        state_dict = cast(dict[object, object], state)

        cleaned_state: dict[str, torch.Tensor] = {}
        for k, v in state_dict.items():
            if not isinstance(k, str) or not isinstance(v, torch.Tensor):
                raise ValueError("Expected named GastroNet tensors")
            new_k = k
            for prefix in ("module.", "backbone.", "encoder.", "model."):
                if new_k.startswith(prefix):
                    new_k = new_k[len(prefix) :]
            if new_k in {"fc.weight", "fc.bias"}:
                continue
            if new_k in cleaned_state:
                raise ValueError("Duplicate GastroNet parameter after prefix removal")
            cleaned_state[new_k] = v

        # The pretrained classification head is discarded for transfer learning.
        base.set_submodule("fc", nn.Identity(), strict=True)
        validate_model_state(base, cleaned_state)
        base.load_state_dict(cleaned_state, strict=True)

    # Remove final fc → feature extractor
    backbone = nn.Sequential(*list(base.children())[:-1])  # [B, 2048, 1, 1]
    return backbone, in_features


def efficientnet_input_features(classifier: nn.Sequential) -> int:
    head = classifier[1]
    if not isinstance(head, nn.Linear):
        raise TypeError("Expected a linear EfficientNet classification head")
    return head.in_features


def _build_efficientnet_b0_backbone() -> tuple[nn.Module, int]:
    """
    Example EfficientNet-B0 backbone with ImageNet weights.
    """
    from torchvision.models import (  # pyright: ignore[reportMissingTypeStubs]
        EfficientNet_B0_Weights,
        efficientnet_b0,
    )

    base = efficientnet_b0(weights=EfficientNet_B0_Weights.IMAGENET1K_V1)
    features = base.features  # this outputs [B, C, H, W]
    backbone = nn.Sequential(
        features,
        nn.AdaptiveAvgPool2d(1),  # [B, C, 1, 1]
    )
    in_features = efficientnet_input_features(base.classifier)
    return backbone, in_features


def create_multilabel_model(
    backbone_name: str,
    num_labels: int,
    backbone_checkpoint: Optional[Path],
    freeze_backbone: bool = True,
) -> MultiLabelBackboneHead:
    """
    Factory to create a multi-label CNN model based on backbone_name.
    """
    backbone_name = backbone_name.lower()

    if backbone_name == "gastro_rn50":
        backbone, in_features = _build_resnet50_backbone(
            weights=None,
            checkpoint=backbone_checkpoint,
        )
    elif backbone_name == "resnet50_imagenet":
        backbone, in_features = _build_resnet50_backbone(
            weights="imagenet",
            checkpoint=None,
        )
    elif backbone_name == "resnet50_random":
        backbone, in_features = _build_resnet50_backbone(
            weights=None,
            checkpoint=None,
        )
    elif backbone_name == "efficientnet_b0_imagenet":
        backbone, in_features = _build_efficientnet_b0_backbone()
    else:
        raise ValueError(f"Unknown backbone_name={backbone_name!r}")

    model = MultiLabelBackboneHead(
        backbone=backbone,
        in_features=in_features,
        num_labels=num_labels,
        freeze_backbone=freeze_backbone,
    )
    return model
