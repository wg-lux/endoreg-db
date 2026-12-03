"""Check discovered model metadata against the canonical ownership inventory."""

import pytest

from scripts.check_lx_dtypes_model_inventory import (
    DEFAULT_INVENTORY,
    classification_errors,
    compare_inventory,
    discover_models,
    load_inventory,
)

pytestmark = pytest.mark.no_db


def test_repository_models_match_reviewed_inventory() -> None:
    names = {
        "AIDatasetSplitPlan",
        "OutboundHubTransferJob",
        "StorageArtifactPublication",
        "StorageNodeActionReceipt",
        "StorageOperatorDispatchReceipt",
        "VideoTranscodeJob",
    }
    labels = {f"endoreg_db.{name}" for name in names}
    inventory = load_inventory(DEFAULT_INVENTORY)
    result = compare_inventory(discover_models(), inventory)
    assert not tuple(entry.label for entry in result.new_models)
    assert not tuple(entry.label for entry in result.stale_models)
    assert not tuple(actual.label for _, actual in result.changed_models)
    assert not classification_errors(inventory)
    assert {
        entry.label
        for entry in inventory.models
        if entry.label in labels and entry.owner == "endoreg_db maintainers"
    } == labels
