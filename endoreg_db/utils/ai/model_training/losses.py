# endoreg_db/utils/ai/model_training/losses.py

from __future__ import annotations

from dataclasses import dataclass
from math import isfinite
from typing import Optional

import torch

from .metrics import known_targets


def compute_class_weights(
    labels: torch.Tensor,
    masks: torch.Tensor,
    eps: float = 1e-6,
) -> torch.Tensor:
    """Normalize inverse counts over classes with known training positives only."""
    if not isfinite(eps) or not 0 <= eps < 1:
        raise ValueError("Weight smoothing must be finite and in [0, 1)")
    counts = known_targets(labels, masks).sum(dim=0, dtype=torch.float32)
    supported = counts > 0
    if not supported.any():
        raise ValueError("Class weighting requires known positive training labels")
    weights = torch.zeros_like(counts)
    inverse = (counts[supported] + eps).reciprocal()
    weights[supported] = inverse / inverse.mean()
    return weights


def _loss_mask(masks: torch.Tensor, class_weights: torch.Tensor | None) -> torch.Tensor:
    known = masks == 1
    if class_weights is None:
        return known
    if class_weights.shape != masks.shape[1:]:
        raise ValueError("Expected one weight per label")
    return known & (class_weights > 0)


@dataclass
class EpochLoss:
    """Combine batch means using the same denominator as masked focal loss."""

    _total: float = 0.0
    _count: int = 0

    def add(
        self,
        loss: torch.Tensor,
        masks: torch.Tensor,
        class_weights: torch.Tensor | None,
    ) -> bool:
        """Return whether this batch contributes any supervised targets."""
        count = int(_loss_mask(masks, class_weights).sum().item())
        if not count:
            return False
        value = loss.item()
        if not isfinite(value):
            raise ValueError("Batch loss must be finite")
        self._total += value * count
        self._count += count
        return True

    def mean(self) -> float:
        if not self._count:
            raise ValueError("Epoch has no known targets for supported classes")
        return self._total / self._count


def focal_loss_with_mask(
    logits: torch.Tensor,
    targets: torch.Tensor,
    masks: torch.Tensor,
    class_weights: Optional[torch.Tensor] = None,
    alpha: float = 0.25,
    gamma: float = 2.0,
    eps: float = 1e-6,
) -> torch.Tensor:
    """
    Multi-label focal loss with:
      - per-label class weights
      - mask to ignore unknown labels.

    logits: [B, C]  raw outputs
    targets: [B, C] 0/1
    masks: [B, C]   1 = known, 0 = unknown
    class_weights: [C] or None
    """
    if logits.ndim != 2 or logits.shape != targets.shape or logits.shape != masks.shape:
        raise ValueError("Expected aligned sample-by-label logits, targets and masks")
    active = _loss_mask(masks, class_weights)
    targets = targets.masked_fill(~active, 0)
    prob = torch.sigmoid(logits).clamp(eps, 1.0 - eps)  # [B, C]

    # p_t: prob if y=1, (1-prob) if y=0
    pt = prob * targets + (1.0 - prob) * (1.0 - targets)

    alpha_factor = alpha * targets + (1.0 - alpha) * (1.0 - targets)
    focal_factor = (1.0 - pt) ** gamma

    loss = -alpha_factor * focal_factor * torch.log(pt)  # [B, C]

    if class_weights is not None:
        loss = loss * class_weights.view(1, -1)

    return loss.masked_fill(~active, 0).sum() / active.sum().clamp(min=1)
