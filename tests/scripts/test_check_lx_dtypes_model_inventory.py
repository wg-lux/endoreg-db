from __future__ import annotations

import ast
from datetime import date
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from scripts.check_lx_dtypes_model_inventory import (
    ModelInventory,
    ModelInventoryEntry,
    ModelKind,
    ModelTarget,
    catalog_contract_errors,
    classification_errors,
    compare_inventory,
    declares_abstract_meta,
    discover_catalog_contract_evidence,
    discover_boundary_references,
    load_inventory,
    refresh_boundary_metadata,
    refresh_runtime_metadata,
    timebox_unclassified_models,
)


def _entry(
    label: str,
    *,
    db_table: str | None = None,
) -> ModelInventoryEntry:
    return ModelInventoryEntry(
        label=label,
        kind=ModelKind.REGISTERED,
        python_path=f"endoreg_db.models.example.{label}",
        source_path="endoreg_db/models/example.py",
        base_classes=["django.db.models.base.Model"],
        db_table=db_table or label.lower(),
        abstract=False,
        proxy=False,
        managed=True,
        json_fields=[],
        custom_clean=False,
        custom_save=False,
        target=ModelTarget.UNCLASSIFIED,
        owner="endoreg_db maintainers",
        rationale="Test fixture awaiting classification.",
    )


def _inventory(*entries: ModelInventoryEntry) -> ModelInventory:
    return ModelInventory(
        feature_id="lx_dtypes_model_standardization",
        models=list(entries),
    )


def test_compare_inventory_accepts_matching_runtime_shape() -> None:
    entry = _entry("endoreg_db.Example")

    comparison = compare_inventory((entry,), _inventory(entry))

    assert comparison.is_clean


def test_compare_inventory_reports_new_stale_and_changed_models() -> None:
    expected_changed = _entry("endoreg_db.Changed")
    actual_changed = _entry("endoreg_db.Changed", db_table="renamed_table")
    new = _entry("endoreg_db.New")
    stale = _entry("endoreg_db.Stale")

    comparison = compare_inventory(
        (actual_changed, new),
        _inventory(expected_changed, stale),
    )

    assert comparison.new_models == (new,)
    assert comparison.stale_models == (stale,)
    assert comparison.changed_models == ((expected_changed, actual_changed),)
    assert not comparison.is_clean


def test_refresh_runtime_metadata_preserves_reviewed_classification(
    tmp_path: Path,
) -> None:
    expected = _entry("endoreg_db.Example")
    expected_data = expected.model_dump()
    expected_data.update(
        {
            "target": ModelTarget.PERSISTENCE_ONLY,
            "owner": "review owner",
            "rationale": "Reviewed persistence-only model.",
            "ownership_evidence": ["review:evidence"],
        }
    )
    reviewed = ModelInventoryEntry.model_validate(expected_data)
    actual_data = reviewed.model_dump()
    actual_data.update(
        {
            "db_table": "renamed_table",
            "custom_clean": True,
            "module_endoreg_schema_imports": ["endoreg_db.schemas.example"],
        }
    )
    actual = ModelInventoryEntry.model_validate(actual_data)
    path = tmp_path / "inventory.yml"

    refresh_runtime_metadata(
        path=path,
        inventory=_inventory(reviewed),
        discovered=(actual,),
    )

    refreshed = load_inventory(path).models[0]
    assert refreshed.db_table == "renamed_table"
    assert refreshed.custom_clean is True
    assert refreshed.module_endoreg_schema_imports == ["endoreg_db.schemas.example"]
    assert refreshed.target is ModelTarget.PERSISTENCE_ONLY
    assert refreshed.owner == "review owner"
    assert refreshed.rationale == "Reviewed persistence-only model."
    assert refreshed.ownership_evidence == ["review:evidence"]


def test_boundary_refresh_round_trips_defaults_and_retains_required_flags(
    tmp_path: Path,
) -> None:
    entry = _entry("endoreg_db.Example")
    entry.boundary_consumers = ["api:endoreg_db/views/example.py"]
    path = tmp_path / "nested" / "inventory.yml"
    inventory = _inventory(entry)
    refresh_boundary_metadata(path=path, inventory=inventory, discovered=(entry,))

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["schema_version"] == inventory.schema_version
    record = raw["models"][0]
    assert "exception_owner" not in record
    assert "json_fields" not in record
    assert record["abstract"] is False
    assert load_inventory(path) == inventory


@pytest.mark.parametrize(
    "field",
    [
        "json_fields",
        "base_classes",
        "ownership_evidence",
        "boundary_consumers",
        "dynamic_model_references",
        "module_lx_dtypes_imports",
        "module_endoreg_schema_imports",
    ],
)
@pytest.mark.parametrize("values", [["b", "a"], ["a", "a"]])
def test_inventory_rejects_unsorted_or_duplicate_values(
    field: str, values: list[str]
) -> None:
    data = _entry("endoreg_db.Example").model_dump()
    data[field] = values
    with pytest.raises(ValidationError, match=f"{field} must be sorted and unique"):
        ModelInventoryEntry.model_validate(data)


def test_classified_model_requires_ownership_evidence() -> None:
    entry_data = _entry("endoreg_db.Example").model_dump()
    entry_data["target"] = ModelTarget.PERSISTENCE_ONLY

    with pytest.raises(ValidationError, match="requires ownership_evidence"):
        ModelInventoryEntry.model_validate(entry_data)


def test_temporary_exception_requires_time_bounded_exit_metadata() -> None:
    entry_data = _entry("endoreg_db.Example").model_dump()
    entry_data.update(
        {
            "target": ModelTarget.TEMPORARY_EXCEPTION,
            "ownership_evidence": ["review:evidence"],
        }
    )

    with pytest.raises(ValidationError, match="requires owner, review date"):
        ModelInventoryEntry.model_validate(entry_data)


def test_timebox_unclassified_models_records_explicit_review_contract(
    tmp_path: Path,
) -> None:
    path = tmp_path / "inventory.yml"

    timebox_unclassified_models(
        path=path,
        inventory=_inventory(_entry("endoreg_db.Example")),
        review_by=date(2026, 10, 31),
    )

    timeboxed = load_inventory(path).models[0]
    assert timeboxed.target is ModelTarget.TEMPORARY_EXCEPTION
    assert timeboxed.exception_review_by == date(2026, 10, 31)
    assert timeboxed.exception_owner == "endoreg_db and lx_dtypes maintainers"
    assert timeboxed.exception_exit_criteria is not None
    assert timeboxed.ownership_evidence


def test_classification_guard_rejects_unclassified_and_expired_exceptions() -> None:
    unclassified = _entry("endoreg_db.Unclassified")
    expired_data = _entry("endoreg_db.Expired").model_dump()
    expired_data.update(
        {
            "target": ModelTarget.TEMPORARY_EXCEPTION,
            "ownership_evidence": ["review:evidence"],
            "exception_owner": "test owner",
            "exception_review_by": date(2026, 7, 1),
            "exception_exit_criteria": "Complete the domain review.",
        }
    )
    expired = ModelInventoryEntry.model_validate(expired_data)

    errors = classification_errors(
        _inventory(expired, unclassified),
        today=date(2026, 7, 30),
    )

    assert errors == (
        "endoreg_db.Expired temporary exception expired on 2026-07-01",
        "endoreg_db.Unclassified remains unclassified",
    )


_EVENT_EVIDENCE = (
    "lx-dtypes:lx_dtypes.models.contracts.reference_catalog.EventReference"
)


def _classified(
    label: str, target: ModelTarget, evidence: list[str]
) -> ModelInventoryEntry:
    data = _entry(label).model_dump()
    data.update({"target": target, "ownership_evidence": evidence})
    return ModelInventoryEntry.model_validate(data)


def test_catalog_contract_guard_accepts_named_shared_contract() -> None:
    entry = _classified(
        "endoreg_db.Event",
        ModelTarget.SHARED_LX_DTYPES_CONTRACT,
        [_EVENT_EVIDENCE],
    )

    assert (
        catalog_contract_errors(
            _inventory(entry), {"endoreg_db.Event": _EVENT_EVIDENCE}
        )
        == ()
    )


def test_catalog_contract_guard_rejects_unnamed_or_local_classification() -> None:
    local = _classified(
        "endoreg_db.Event",
        ModelTarget.PERSISTENCE_ONLY,
        ["endoreg_db/models/medical/event.py:Event"],
    )

    errors = catalog_contract_errors(
        _inventory(local),
        {
            "endoreg_db.Event": _EVENT_EVIDENCE,
            "endoreg_db.Missing": _EVENT_EVIDENCE,
        },
    )

    assert errors == (
        "endoreg_db.Event is validated by a reference-catalog contract but "
        "classified as persistence_only",
        f"endoreg_db.Event ownership_evidence must name {_EVENT_EVIDENCE}",
        "endoreg_db.Missing is catalog-bound but missing from the inventory",
    )


def test_catalog_contract_findings_do_not_fail_the_preflight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from scripts import check_lx_dtypes_model_inventory as checker

    local = _classified(
        "endoreg_db.Event",
        ModelTarget.PERSISTENCE_ONLY,
        ["endoreg_db/models/medical/event.py:Event"],
    )
    path = tmp_path / "inventory.yml"
    path.write_text(
        yaml.safe_dump(_inventory(local).model_dump(mode="json"), sort_keys=False),
        encoding="utf-8",
    )
    monkeypatch.setattr(checker, "discover_models", lambda: (local,))
    monkeypatch.setattr(
        checker,
        "discover_catalog_contract_evidence",
        lambda: (
            {"endoreg_db.Event": _EVENT_EVIDENCE},
            (
                "endoreg_db.Orphan reference kind orphan has no lx-dtypes record contract",
            ),
        ),
    )
    monkeypatch.setattr("sys.argv", ["check", "--inventory", str(path)])

    assert checker.main() == 0
    output = capsys.readouterr().out
    assert "ADVISORY endoreg_db.Orphan reference kind orphan" in output
    assert "ADVISORY endoreg_db.Event is validated by a reference-catalog" in output


def test_catalog_contract_discovery_names_a_record_for_every_bound_model() -> None:
    evidence, unbound = discover_catalog_contract_evidence()

    assert unbound == ()
    assert evidence["endoreg_db.Event"] == _EVENT_EVIDENCE
    assert all(
        value.startswith("lx-dtypes:lx_dtypes.models.contracts.reference_catalog.")
        for value in evidence.values()
    )


def test_boundary_reference_discovery_tracks_static_and_dynamic_consumers(
    tmp_path: Path,
) -> None:
    source_root = tmp_path / "endoreg_db"
    service_path = source_root / "services" / "example.py"
    service_path.parent.mkdir(parents=True)
    service_path.write_text(
        "from somewhere import Example\n"
        "MODEL_LABEL = 'endoreg_db.Example'\n"
        "def use(value: Example) -> Example:\n"
        "    return value\n",
        encoding="utf-8",
    )
    model_path = source_root / "models" / "example.py"
    model_path.parent.mkdir(parents=True)
    model_path.write_text("Example = object\n", encoding="utf-8")
    (service_path.parent / "structure.yml").write_text(
        "summary: Example service\n", encoding="utf-8"
    )
    (service_path.parent / "preset.yml").write_text(
        "model: Example\n", encoding="utf-8"
    )
    entry = _entry("endoreg_db.Example")

    references = discover_boundary_references((entry,), source_root=source_root)

    assert references == {
        "endoreg_db.Example": (
            (
                "service:endoreg_db/services/example.py",
                "service:endoreg_db/services/preset.yml",
            ),
            ("endoreg_db/services/example.py",),
        )
    }


def test_abstract_meta_detection_requires_literal_true() -> None:
    tree = ast.parse(
        """
class AbstractExample:
    class Meta:
        abstract = True

class ConcreteExample:
    class Meta:
        abstract = False
"""
    )
    abstract_example, concrete_example = (
        node for node in tree.body if isinstance(node, ast.ClassDef)
    )

    assert declares_abstract_meta(abstract_example)
    assert not declares_abstract_meta(concrete_example)
