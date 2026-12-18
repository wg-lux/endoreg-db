from __future__ import annotations

import pytest

from endoreg_db.models.state.report_import_attempt import ReportImportAttempt
from endoreg_db.services.reports.import_state_machine import (
    validate_report_import_claim,
    validate_report_import_failure,
    validate_report_import_success,
    validate_report_import_ownership_lost,
)

pytestmark = pytest.mark.no_db


REPORT_STATUSES = dict(ReportImportAttempt.STATUS_CHOICES).keys()
REPORT_STATUS_INPUTS = (*REPORT_STATUSES, "", "unknown")


def test_report_import_ownership_loss_has_durable_lost_state() -> None:
    assert ReportImportAttempt.STATUS_LOST == "lost"
    assert ReportImportAttempt.STATUS_LOST in REPORT_STATUSES


@pytest.mark.parametrize("current_status", REPORT_STATUS_INPUTS)
@pytest.mark.parametrize("interrupted", [False, True])
def test_report_claim_contract_is_exhaustive(
    current_status: str, interrupted: bool
) -> None:
    permitted = current_status in {"idle", "succeeded", "failed", "lost"} or (
        current_status == "active" and interrupted
    )
    if permitted:
        validate_report_import_claim(
            current_status=current_status, interrupted=interrupted
        )
    else:
        with pytest.raises(ValueError, match="invalid ReportImportAttempt claim"):
            validate_report_import_claim(
                current_status=current_status, interrupted=interrupted
            )


@pytest.mark.parametrize("current_status", REPORT_STATUS_INPUTS)
@pytest.mark.parametrize("outcome", ["succeeded", "failed", "lost"])
def test_report_outcome_contract_is_exhaustive(
    current_status: str, outcome: str
) -> None:
    validators = {
        "succeeded": validate_report_import_success,
        "failed": validate_report_import_failure,
        "lost": validate_report_import_ownership_lost,
    }
    allowed = {
        "idle": {"failed", "lost"},
        "active": {"succeeded", "failed", "lost"},
        "succeeded": {"succeeded"},
        "failed": {"failed"},
        "lost": {"lost"},
    }
    assert allowed.keys() == REPORT_STATUSES
    if outcome in allowed.get(current_status, set()):
        validators[outcome](current_status=current_status)
    else:
        message = (
            "invalid operation lifecycle transition"
            if current_status in allowed
            else "unknown ReportImportAttempt status"
        )
        with pytest.raises(ValueError, match=message):
            validators[outcome](current_status=current_status)
