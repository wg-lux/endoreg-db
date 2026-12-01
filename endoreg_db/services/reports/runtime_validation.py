from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol, cast

from lx_dtypes.models.contracts.dtypes_record_persistence import (
    parse_dtypes_record_persistence_payload,
)
from lx_dtypes.models.contracts.patient_examination_report import (
    ReportJsonObject,
    report_json_safe,
)
from lx_dtypes.terminology.terminology_loader import load_module_kb
from lx_dtypes.terminology.terminology_service import TerminologyError
from lx_dtypes.models.ledger.p_examination.Pydantic import PExamination
from pydantic import ValidationError as PydanticValidationError

from endoreg_db import endoreg_rust_backend as native
from endoreg_db.models.medical.patient.patient_examination import PatientExamination


class _KnowledgeBaseRuntime(Protocol):
    def evaluate_report_template_validators(
        self,
        name: str,
        p_examination: PExamination,
    ) -> Mapping[str, object]: ...


class ReportRuntimeValidationError(ValueError):
    def __init__(self, result: ReportJsonObject) -> None:
        super().__init__("Report template runtime validation failed.")
        self.result = result


def validate_final_report_submission(
    patient_examination: PatientExamination,
    *,
    template_name: str,
) -> ReportJsonObject:
    """Run the published template validators against the persisted ledger snapshot."""
    identity = native.normalize_report_runtime_terminology(
        patient_examination.knowledge_base_module,
        patient_examination.knowledge_base_version,
    )
    if identity is None:
        raise ReportRuntimeValidationError(
            native.report_runtime_validation_issue("missing_knowledge_base_identity")
        )
    module_name, version = identity

    try:
        persisted = parse_dtypes_record_persistence_payload(
            patient_examination.dtypes_record
        )
    except PydanticValidationError as exc:
        raise ReportRuntimeValidationError(
            native.report_runtime_validation_issue("invalid_persisted_report_ledger")
        ) from exc
    if not native.report_runtime_terminology_matches(
        module_name,
        version,
        persisted.knowledge_base_module,
        persisted.knowledge_base_version,
    ):
        raise ReportRuntimeValidationError(
            native.report_runtime_validation_issue("knowledge_base_identity_mismatch")
        )

    payload = PExamination.model_validate(
        persisted.model_dump(mode="python", exclude_none=True)
    )
    try:
        knowledge_base = cast(
            _KnowledgeBaseRuntime,
            load_module_kb(module_name, version=version),
        )
        result_value = report_json_safe(
            knowledge_base.evaluate_report_template_validators(
                template_name,
                p_examination=payload,
            )
        )
        if not isinstance(result_value, dict):
            raise ValueError("Report template validators must return an object.")
        result = result_value
    except (TerminologyError, KeyError, ValueError) as exc:
        raise ReportRuntimeValidationError(
            native.report_runtime_validation_issue(
                "report_template_validation_unavailable"
            )
        ) from exc
    if not native.report_runtime_validation_result_is_admitted(result):
        raise ReportRuntimeValidationError(result)
    return result


__all__ = [
    "ReportRuntimeValidationError",
    "validate_final_report_submission",
]
