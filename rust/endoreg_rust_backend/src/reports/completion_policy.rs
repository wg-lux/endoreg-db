use std::cmp::Ordering;

use pyo3::prelude::*;
use pyo3::types::PyInt;
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction,
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

inventory::submit! {
    PyFunctionInfo {
        name: "project_report_completion_attempt",
        args: &[
            ArgInfo { name: "reference_token", r#type: || TypeInfo::builtin("int") },
            ArgInfo { name: "canonical_token", r#type: || TypeInfo::builtin("int") },
            ArgInfo { name: "canonical_succeeded", r#type: || TypeInfo::builtin("bool") },
            ArgInfo { name: "job_succeeded", r#type: || TypeInfo::builtin("bool") },
        ],
        r#return: || TypeInfo::with_module("typing.Literal['current', 'published', 'superseded']", "typing".into()),
        doc: "Classify a report job reference against an existing canonical attempt.",
        signature: None,
        module: None,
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
        args: &[
            ArgInfo { name: "attempt", r#type: || TypeInfo::builtin("str") },
            ArgInfo { name: "reused", r#type: || TypeInfo::builtin("bool") },
            ArgInfo { name: "processed_digest", r#type: || TypeInfo::builtin("str | None") },
            ArgInfo { name: "expected", r#type: || TypeInfo::builtin("tuple[str, str | None, str | None]") },
            ArgInfo { name: "receipt", r#type: || TypeInfo::builtin("tuple[str, str, str] | None") },
        ],
        r#return: || TypeInfo::with_module("typing.Literal['validated', 'legacy_unverified', 'invalid']", "typing".into()),
        doc: "Check a validated receipt against the exact referenced source, owner and artifact.",
        signature: None,
        module: None,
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
