"""Check the real training and evaluation loops with uneven supervision."""

# pyright: reportPrivateUsage=false
from math import isclose

import pytest
import torch

from endoreg_db.utils.ai.model_training import trainer_gastronet_multilabel as trainer
from endoreg_db.utils.ai.model_training.config import TrainingConfig

pytestmark = pytest.mark.no_db


def test_epoch_loss_is_independent_of_batch_boundaries() -> None:
    model = torch.nn.Linear(2, 2, bias=False)
    with torch.no_grad():
        model.weight.copy_(torch.eye(2))
    # Freeze parameter updates while exercising the actual optimizer and backward pass.
    optimizer = torch.optim.SGD(model.parameters(), lr=0.0, momentum=0.9)
    runtime = trainer._TrainingRuntime(
        model=model,
        optimizer=optimizer,
        scheduler=None,
        warmup_epochs=0,
        base_learning_rates=[0.0],
        class_weights=torch.tensor([1.0, 0.0]),
        device=torch.device("cpu"),
    )
    config = TrainingConfig(dataset_id=1, device="cpu")
    inputs = torch.tensor([[2.0, 1.0], [3.0, 1.0], [1.0, 1.0], [-3.0, 1.0]])
    targets = torch.ones_like(inputs)
    masks = torch.ones_like(inputs)
    masks[2, 0] = 0
    batch = (inputs, targets, masks)
    split = [
        (inputs[s], targets[s], masks[s]) for s in (slice(2), slice(2, 3), slice(3, 4))
    ]
    expected = trainer._evaluate(runtime, [batch], config)
    actual = trainer._evaluate(runtime, split, config)
    assert isclose(actual.loss, expected.loss, rel_tol=1e-6)
    assert actual.metrics == expected.metrics
    assert actual.metrics["per_label"][1]["support"] == 4
    assert isclose(
        trainer._train_epoch(runtime, split, config), expected.loss, rel_tol=1e-6
    )
