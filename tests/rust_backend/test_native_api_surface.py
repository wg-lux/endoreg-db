"""The crate split must not change the Python-facing native API.

Feature ``hub_intake_gateway``, criterion ``crate_workspace_split``.
"""

from __future__ import annotations

import inspect

import pytest

from endoreg_db import endoreg_rust_backend as native
from tests.rust_backend.native_api_surface import (
    load_snapshot,
    stub_api_surface,
)

pytestmark = pytest.mark.no_db


def test_type_stub_matches_the_committed_api_snapshot() -> None:
    current = stub_api_surface()
    snapshot = load_snapshot()

    removed_functions = sorted(set(snapshot["functions"]) - set(current["functions"]))
    removed_classes = sorted(set(snapshot["classes"]) - set(current["classes"]))
    assert not removed_functions, f"native functions removed: {removed_functions}"
    assert not removed_classes, f"native classes removed: {removed_classes}"
    assert current == snapshot, (
        "The native API changed. Regenerate the snapshot only for an intentional "
        "change: python -m tests.rust_backend.native_api_surface --write"
    )


def test_compiled_module_exports_every_snapshot_function() -> None:
    snapshot = load_snapshot()
    missing = sorted(
        name for name in snapshot["functions"] if not hasattr(native, name)
    )
    assert not missing, f"compiled module lacks stubbed functions: {missing}"
    not_callable = sorted(
        name for name in snapshot["functions"] if not callable(getattr(native, name))
    )
    assert not not_callable, f"stubbed functions are not callable: {not_callable}"


def test_compiled_module_exports_every_snapshot_class_and_member() -> None:
    snapshot = load_snapshot()
    missing: list[str] = []
    for class_name, surface in snapshot["classes"].items():
        native_class = getattr(native, class_name, None)
        if not inspect.isclass(native_class):
            missing.append(class_name)
            continue
        for member_name, member in surface["members"].items():
            # Instance attributes declared in the stub exist only on instances.
            if member["kind"] == "attribute":
                continue
            if not hasattr(native_class, member_name):
                missing.append(f"{class_name}.{member_name}")
    assert not missing, f"compiled module lacks stubbed classes or members: {missing}"
