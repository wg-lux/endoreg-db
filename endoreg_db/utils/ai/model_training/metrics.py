# endoreg_db/utils/ai/model_training/metrics.py
from __future__ import annotations

from typing import TypedDict

import torch


class PerLabelStats(TypedDict):
    precision: float | None
    recall: float | None
    f1: float | None
    support: int


class MetricsResult(TypedDict):
    precision: float
    recall: float
    f1: float
    accuracy: float
    tp: float
    fp: float
    tn: float
    fn: float
    per_label: list[PerLabelStats]


def known_targets(targets: torch.Tensor, masks: torch.Tensor) -> torch.Tensor:
    """Validate binary supervision and zero masked values before any arithmetic."""
    if targets.ndim != 2 or targets.shape != masks.shape:
        raise ValueError("Expected aligned sample-by-label targets and masks")
    if not ((masks == 0) | (masks == 1)).all() or not masks.any():
        raise ValueError("Expected binary masks and at least one known label")
    if not ((masks == 0) | (targets == 0) | (targets == 1)).all():
        raise ValueError("Known targets must be binary")

    return targets.masked_fill(masks == 0, 0)


def compute_metrics(
    logits: torch.Tensor,
    targets: torch.Tensor,
    masks: torch.Tensor,
    threshold: float = 0.5,
) -> MetricsResult:
    """
    Computes multi-label metrics:
      - Global Precision/Recall/F1
      - Per-label Precision/Recall/F1
    """
    if logits.shape != targets.shape:
        raise ValueError("Expected aligned sample-by-label logits, targets and masks")
    if isinstance(threshold, bool) or not 0 <= threshold <= 1:
        raise ValueError("Probability threshold must be between zero and one")
    if not torch.isfinite(logits).all():
        raise ValueError("Evaluation logits must be finite")
    targets = known_targets(targets, masks).int()

    probs = torch.sigmoid(logits)
    preds = (probs > threshold).int()
    masks = masks.int()

    # Only evaluate where mask == 1
    preds = preds * masks

    tp = (preds * targets).sum().item()
    fp = (preds * (1 - targets)).sum().item()
    fn = ((1 - preds) * targets).sum().item()
    # Zeroing both values above would otherwise count unknowns as true negatives.
    tn = ((1 - preds) * (1 - targets) * masks).sum().item()

    precision = tp / (tp + fp + 1e-6)
    recall = tp / (tp + fn + 1e-6)
    f1 = 2 * precision * recall / (precision + recall + 1e-6)
    accuracy = (tp + tn) / (tp + tn + fp + fn + 1e-6)

    # ------- PER-LABEL METRICS -------
    per_label: list[PerLabelStats] = []
    num_labels = targets.shape[1]

    for j in range(num_labels):
        t = targets[:, j]
        p = preds[:, j]
        m = masks[:, j]

        # consider only known labels
        valid_idx = m == 1
        if valid_idx.sum() == 0:
            per_label.append(
                {"precision": None, "recall": None, "f1": None, "support": 0}
            )
            continue

        t = t[valid_idx]
        p = p[valid_idx]

        tp_j = ((p == 1) & (t == 1)).sum().item()
        fp_j = ((p == 1) & (t == 0)).sum().item()
        fn_j = ((p == 0) & (t == 1)).sum().item()

        precision_j = tp_j / (tp_j + fp_j + 1e-6)
        recall_j = tp_j / (tp_j + fn_j + 1e-6)
        f1_j = 2 * precision_j * recall_j / (precision_j + recall_j + 1e-6)

        per_label.append(
            {
                "precision": precision_j,
                "recall": recall_j,
                "f1": f1_j,
                "support": int(t.sum().item()),
            }
        )

    return {
        "precision": precision,
        "recall": recall,
        "f1": f1,
        "accuracy": accuracy,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "per_label": per_label,
    }
