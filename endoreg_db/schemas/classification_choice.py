"""Shared persistence validation for classification-choice JSON contracts."""

from __future__ import annotations

from typing import Any, cast

from lx_dtypes.models.contracts.patient_finding_classification_runtime import (
    PatientFindingClassificationNumericalDescriptorsData,
    PatientFindingClassificationNumericalDescriptorsPayload,
    PatientFindingClassificationSubcategoriesData,
    PatientFindingClassificationSubcategoriesPayload,
)
from pydantic import (
    TypeAdapter,
    ValidationError,
)


from lx_dtypes.models.contracts.reference_metadata import (
    ClassificationSubcategoryDefinition,
    ClassificationNumericalDescriptorDefinition,
)

from endoreg_db import endoreg_rust_backend as native


_Subcategories = TypeAdapter(dict[str, ClassificationSubcategoryDefinition])
_NumericalDescriptors = TypeAdapter(
    dict[str, ClassificationNumericalDescriptorDefinition]
)


class ClassificationChoiceJSONValidationError(ValueError):
    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(message)
        self.field_name = field_name


def validate_classification_choice_json(
    value: object,
    *,
    field_name: str,
) -> dict[str, dict[str, object]]:
    """Validate and canonicalize one classification-choice JSON mapping.

    Empty mappings remain valid because the models have historically used them
    as the default for choices without metadata.  Non-empty mappings must use
    the strict shared lx_dtypes contracts.
    """

    inspection = native.inspect_classification_choice(value)
    if inspection == "not_object":
        raise ClassificationChoiceJSONValidationError(
            field_name, f"{field_name} must be a JSON object"
        )
    if inspection == "non_finite":
        raise ClassificationChoiceJSONValidationError(
            field_name, f"{field_name} does not allow NaN or infinite floats"
        )
    if inspection == "required_not_boolean":
        raise ClassificationChoiceJSONValidationError(
            field_name, f"{field_name}.required must be a boolean"
        )

    # Finding choices use the runtime shape (``value``), while the other
    # classification choices use definition metadata (``default``).
    if inspection == "runtime":
        runtime_contract = (
            PatientFindingClassificationSubcategoriesPayload
            if field_name == "subcategories"
            else PatientFindingClassificationNumericalDescriptorsPayload
        )
        try:
            runtime_payload = runtime_contract.model_validate(value)
        except ValidationError as exc:
            raise ClassificationChoiceJSONValidationError(
                field_name,
                f"{field_name} does not match the runtime contract: {exc}",
            ) from exc
        return runtime_payload.model_dump(mode="json")

    adapter = _Subcategories if field_name == "subcategories" else _NumericalDescriptors
    try:
        validated = adapter.validate_python(value)
    except ValidationError as exc:
        raise ClassificationChoiceJSONValidationError(
            field_name, f"{field_name} does not match the shared contract: {exc}"
        ) from exc

    return {
        key: item.model_dump(mode="json", by_alias=True, exclude_unset=True)
        for key, item in validated.items()
    }


def validate_classification_choice_json_fields(instance: Any) -> None:
    """Normalize both persisted JSON fields on a classification model."""

    instance.subcategories = validate_classification_choice_json(
        instance.subcategories,
        field_name="subcategories",
    )
    instance.numerical_descriptors = validate_classification_choice_json(
        instance.numerical_descriptors,
        field_name="numerical_descriptors",
    )


def build_patient_finding_subcategories(
    value: object,
) -> PatientFindingClassificationSubcategoriesData:
    """Project a knowledge-base definition into patient runtime state."""

    definitions = validate_classification_choice_json(
        value,
        field_name="subcategories",
    )
    runtime_payload = native.project_classification_choice(definitions, False)
    return cast(
        PatientFindingClassificationSubcategoriesData,
        PatientFindingClassificationSubcategoriesPayload.model_validate(
            runtime_payload
        ).model_dump(mode="json"),
    )


def build_patient_finding_numerical_descriptors(
    value: object,
) -> PatientFindingClassificationNumericalDescriptorsData:
    """Project numerical knowledge-base definitions into patient runtime state."""

    definitions = validate_classification_choice_json(
        value,
        field_name="numerical_descriptors",
    )
    runtime_payload = native.project_classification_choice(definitions, True)
    return cast(
        PatientFindingClassificationNumericalDescriptorsData,
        PatientFindingClassificationNumericalDescriptorsPayload.model_validate(
            runtime_payload
        ).model_dump(mode="json"),
    )


__all__ = [
    "ClassificationNumericalDescriptorDefinition",
    "ClassificationChoiceJSONValidationError",
    "ClassificationSubcategoryDefinition",
    "build_patient_finding_numerical_descriptors",
    "build_patient_finding_subcategories",
    "validate_classification_choice_json",
    "validate_classification_choice_json_fields",
]
