from __future__ import annotations

from collections.abc import Mapping
from typing import cast

import pytest
from pydantic import ValidationError as PydanticValidationError

from endoreg_db.models import PatientExamination
from endoreg_db.services.reports.runtime_validation import (
    ReportRuntimeValidationError,
    validate_final_report_submission,
)

pytestmark = pytest.mark.no_db


class _KnowledgeBase:
    def __init__(self, result: Mapping[str, object]) -> None:
        self._result = result

    def evaluate_report_template_validators(
        self,
        name: str,
        *,
        p_examination: object,
    ) -> Mapping[str, object]:
        assert name == "star_upper_gi_main"
        assert getattr(p_examination, "examination") == "gastroscopy"
        return self._result


def _issue_code(result: Mapping[str, object]) -> str:
    issues = result.get("issues")
    assert isinstance(issues, list)
    typed_issues = cast(list[object], issues)
    assert typed_issues
    first_issue = typed_issues[0]
    assert isinstance(first_issue, Mapping)
    issue_mapping = cast(Mapping[object, object], first_issue)
    code = issue_mapping.get("code")
    assert isinstance(code, str)
    return code


def _patient_examination() -> PatientExamination:
    return PatientExamination(
        knowledge_base_module="report_template_examples",
        knowledge_base_version="0.1.0",
        dtypes_record={
            "patient": "patient",
            "examination": "gastroscopy",
            "knowledge_base_module": "report_template_examples",
            "knowledge_base_version": "0.1.0",
        },
    )


def test_final_report_runtime_validation_returns_typed_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def load_successful_kb(module_name: str, *, version: str) -> _KnowledgeBase:
        assert module_name == "report_template_examples"
        assert version == "0.1.0"
        return _KnowledgeBase(
            {
                "template_name": "star_upper_gi_main",
                "ok": True,
                "evaluated_findings_count": 0,
                "issues": [],
            }
        )

    monkeypatch.setattr(
        "endoreg_db.services.reports.runtime_validation.load_module_kb",
        load_successful_kb,
    )

    patient_examination = _patient_examination()
    patient_examination.knowledge_base_module = "\u2003report_template_examples\u001c"
    patient_examination.knowledge_base_version = " 0.1.0\n"
    result = validate_final_report_submission(
        patient_examination,
        template_name="star_upper_gi_main",
    )

    assert result["ok"] is True
    assert result["template_name"] == "star_upper_gi_main"


@pytest.mark.parametrize("ok", [False, 1, "true", None])
def test_final_report_runtime_validation_rejects_failed_requirements(
    monkeypatch: pytest.MonkeyPatch,
    ok: bool | int | str | None,
) -> None:
    def load_failing_kb(*_args: object, **_kwargs: object) -> _KnowledgeBase:
        return _KnowledgeBase(
            {
                "template_name": "star_upper_gi_main",
                "ok": ok,
                "evaluated_findings_count": 0,
                "issues": [
                    {"code": "required_finding_missing", "message": "Befund fehlt."}
                ],
            }
        )

    monkeypatch.setattr(
        "endoreg_db.services.reports.runtime_validation.load_module_kb",
        load_failing_kb,
    )

    with pytest.raises(ReportRuntimeValidationError) as exc_info:
        validate_final_report_submission(
            _patient_examination(),
            template_name="star_upper_gi_main",
        )

    assert exc_info.value.result["ok"] is ok
    assert _issue_code(exc_info.value.result) == "required_finding_missing"


def test_final_report_runtime_validation_rejects_missing_kb_identity() -> None:
    patient_examination = PatientExamination(
        knowledge_base_module="\u2003",
        knowledge_base_version="0.1.0",
        dtypes_record={},
    )

    with pytest.raises(ReportRuntimeValidationError) as exc_info:
        validate_final_report_submission(
            patient_examination,
            template_name="star_upper_gi_main",
        )

    assert exc_info.value.result == {
        "ok": False,
        "issues": [
            {
                "code": "missing_knowledge_base_identity",
                "message": (
                    "Ein finaler Bericht benötigt eine festgelegte Terminologie "
                    "(Modul und Version)."
                ),
            }
        ],
    }


def test_final_report_runtime_validation_preserves_invalid_ledger_cause() -> None:
    patient_examination = _patient_examination()
    patient_examination.dtypes_record = {}

    with pytest.raises(ReportRuntimeValidationError) as exc_info:
        validate_final_report_submission(
            patient_examination,
            template_name="star_upper_gi_main",
        )

    assert _issue_code(exc_info.value.result) == "invalid_persisted_report_ledger"
    assert isinstance(exc_info.value.__cause__, PydanticValidationError)


@pytest.mark.parametrize("persisted_version", ["0.2.0", None])
def test_final_report_runtime_validation_rejects_mismatched_ledger_identity(
    persisted_version: str | None,
) -> None:
    patient_examination = _patient_examination()
    patient_examination.dtypes_record = {
        "patient": "patient",
        "examination": "gastroscopy",
        "knowledge_base_module": (
            "report_template_examples" if persisted_version is not None else None
        ),
        "knowledge_base_version": persisted_version,
    }

    with pytest.raises(ReportRuntimeValidationError) as exc_info:
        validate_final_report_submission(
            patient_examination,
            template_name="star_upper_gi_main",
        )

    assert _issue_code(exc_info.value.result) == "knowledge_base_identity_mismatch"
    assert exc_info.value.__cause__ is None


def test_final_report_runtime_validation_preserves_unavailable_template_cause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_template = KeyError("missing template")

    def load_missing_kb(*_args: object, **_kwargs: object) -> _KnowledgeBase:
        raise missing_template

    monkeypatch.setattr(
        "endoreg_db.services.reports.runtime_validation.load_module_kb", load_missing_kb
    )
    with pytest.raises(ReportRuntimeValidationError) as exc_info:
        validate_final_report_submission(
            _patient_examination(),
            template_name="star_upper_gi_main",
        )

    assert (
        _issue_code(exc_info.value.result) == "report_template_validation_unavailable"
    )
    assert exc_info.value.__cause__ is missing_template
