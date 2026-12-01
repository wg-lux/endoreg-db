from __future__ import annotations

from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command

from endoreg_db.models.other.clinical_reference_import import ClinicalReferenceImport
from endoreg_db.models.other.reference_catalog_import import ReferenceCatalogImport
from endoreg_db.services.reference_data.catalog import CatalogPlan
from tests.helpers.data_loader import load_data


def _run(*args: str) -> CatalogPlan:
    out = StringIO()
    call_command("load_base_db_data", *args, stdout=out)
    return CatalogPlan.model_validate_json(out.getvalue())


@pytest.mark.django_db
def test_repeated_base_data_load_is_idempotent() -> None:
    first = _run()
    assert first.can_import
    assert first.changes
    assert (first.module, first.version) == ("endoreg_reference", "2.0.0")
    assert first.clinical_plan is not None

    # Receipts written with lx-dtypes 0.7.6 must stay valid after a parser upgrade.
    assert first.snapshot_id == (
        "sha256:50997f31d151530546f404a52745d7b37661caf51e06d3eefdd3016e0e896b02"
    )
    assert first.clinical_plan.snapshot_id == (
        "sha256:8c3c96b742f961549c24722823658ccd2430915add91a65e9990f4b84888fac8"
    )
    catalogue_receipt = ReferenceCatalogImport.objects.get()
    clinical_receipt = ClinicalReferenceImport.objects.get()

    with patch(
        "endoreg_db.management.commands.import_reference_catalog.plan_reference_catalog",
        side_effect=AssertionError("Unchanged bootstrap must reuse both receipts"),
    ):
        repeat = _run("--reconcile-legacy")

    for result in (repeat, _run("--verify")):
        assert result.can_import and result.unchanged
        assert result.snapshot_id == first.snapshot_id
        assert {change.action for change in result.changes} == {"reuse"}
        assert result.clinical_plan is not None
        assert result.clinical_plan.unchanged
        assert result.clinical_plan.snapshot_id == first.clinical_plan.snapshot_id
    assert ReferenceCatalogImport.objects.get().pk == catalogue_receipt.pk
    assert ClinicalReferenceImport.objects.get().pk == clinical_receipt.pk


@pytest.mark.django_db
def test_compatibility_loaders_use_current_sources_together() -> None:
    _run()
    load_data()
    first = _run()
    assert first.unchanged
    load_data()
    assert _run().unchanged
    assert not ReferenceCatalogImport.objects.filter(
        module="endoreg_reference", version="1.0.0"
    ).exists()
