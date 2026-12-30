use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use std::cmp::Ordering;

use pyo3::prelude::*;
use pyo3::types::PyInt;
use pyo3_stub_gen::{derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo};

inventory::submit! {
    PyFunctionInfo {
        name: "project_report_completion_attempt",
        parameters: &[
            parameter("reference_token", || annotation("int")),
            parameter("canonical_token", || annotation("int")),
            parameter("canonical_succeeded", || annotation("bool")),
            parameter("job_succeeded", || annotation("bool")),
        ],
        r#return: || annotation("typing.Literal['current', 'published', 'superseded']"),
        doc: "Classify a report job reference against an existing canonical attempt.",
        ..FUNCTION_STUB
    }
}

/// Classify a report job reference against an existing canonical attempt.
#[pyfunction]
pub(crate) fn project_report_completion_attempt(
    reference_token: &Bound<'_, PyInt>,
    canonical_token: &Bound<'_, PyInt>,
    canonical_succeeded: bool,
    job_succeeded: bool,
) -> PyResult<&'static str> {
    Ok(match reference_token.compare(canonical_token)? {
        Ordering::Equal => "current",
        // An older job may retain published evidence but gains no execution ownership.
        Ordering::Less if canonical_succeeded && job_succeeded => "published",
        _ => "superseded",
    })
}

inventory::submit! {
    PyFunctionInfo {
        name: "project_report_completion_extraction",
        parameters: &[
            parameter("attempt", || annotation("str")),
            parameter("reused", || annotation("bool")),
            parameter("processed_digest", || annotation("str | None")),
            parameter("expected", || annotation("tuple[str, str | None, str | None]")),
            parameter("receipt", || annotation("tuple[str, str, str] | None")),
        ],
        r#return: || annotation("typing.Literal['validated', 'legacy_unverified', 'invalid']"),
        doc: "Check a validated receipt against the exact referenced source, owner and artifact.",
        ..FUNCTION_STUB
    }
}

/// Check a validated receipt against the exact referenced source, owner and artifact.
#[pyfunction]
#[pyo3(signature = (attempt, reused, processed_digest, expected, receipt))]
pub(crate) fn project_report_completion_extraction(
    attempt: &str,
    reused: bool,
    processed_digest: &Bound<'_, PyAny>,
    expected: (String, Option<String>, Option<String>),
    receipt: Option<(String, String, String)>,
) -> PyResult<&'static str> {
    let (expected_source, expected_owner, expected_artifact) = expected;
    let Some((source, owner, artifact)) = receipt else {
        return Ok(
            if attempt == "current"
                && reused
                && expected_owner.is_none()
                && expected_artifact.is_none()
            {
                "legacy_unverified"
            } else {
                "invalid"
            },
        );
    };
    Ok(
        if source == expected_source
            && processed_digest.eq(&artifact)?
            && Some(owner) == expected_owner
            && Some(artifact) == expected_artifact
        {
            "validated"
        } else {
            "invalid"
        },
    )
}

/// Admit a successful delivery only when the canonical attempt and extraction evidence agree.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn report_completion_is_verified(
    job_succeeded: bool,
    attempt: &str,
    canonical_succeeded: bool,
    extraction: &str,
) -> bool {
    job_succeeded
        && matches!(attempt, "current" | "published")
        && canonical_succeeded
        && matches!(extraction, "validated" | "legacy_unverified")
}
