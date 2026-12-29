//! Configuration and receipt validation for the Snakemake import workflow.

use crate::errors::validation_error;
use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::types::{PyBytes, PyDateTime, PyDelta, PyInt, PyString};
use pyo3::{prelude::*, Borrowed};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo, PyStubType, TypeInfo,
};
use std::collections::{BTreeMap, BTreeSet, HashSet};

/// Enforce the declared thread budget without narrowing configuration integers.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_workflow_thread_budgets<'py>(
    threads: &Bound<'py, PyInt>,
    rust_workers: &Bound<'py, PyInt>,
    ffmpeg_threads: &Bound<'py, PyInt>,
) -> PyResult<()> {
    if rust_workers.gt(threads)? {
        return Err(validation_error("rust_workers cannot exceed threads"));
    }
    if ffmpeg_threads.gt(threads)? {
        return Err(validation_error("ffmpeg_threads cannot exceed threads"));
    }
    Ok(())
}

/// Cap the worker pools to the effective Snakemake allocation.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn plan_workflow_stage_threads<'py>(
    allocated_threads: Bound<'py, PyInt>,
    rust_workers: Bound<'py, PyInt>,
    ffmpeg_threads: Bound<'py, PyInt>,
) -> PyResult<(Bound<'py, PyInt>, Bound<'py, PyInt>)> {
    if allocated_threads.lt(1)? {
        return Err(validation_error(
            "Snakemake allocated_threads must be greater than zero",
        ));
    }
    let cap = |workers: Bound<'py, PyInt>| -> PyResult<Bound<'py, PyInt>> {
        if workers.lt(&allocated_threads)? {
            Ok(workers)
        } else {
            Ok(allocated_threads.clone())
        }
    };
    Ok((cap(rust_workers)?, cap(ffmpeg_threads)?))
}

// UTF-8 with surrogatepass retains Python's codepoint ordering and exact diagnostics.
#[derive(PartialEq, Eq, PartialOrd, Ord, Hash)]
pub(crate) struct WorkflowIdentifier(Vec<u8>);

impl<'py> FromPyObject<'_, 'py> for WorkflowIdentifier {
    type Error = PyErr;

    fn extract(source: Borrowed<'_, 'py, PyAny>) -> PyResult<Self> {
        let text = source.cast::<PyString>()?;
        let encoded = source
            .py()
            .get_type::<PyString>()
            .call_method1("encode", (text, "utf-8", "surrogatepass"))?
            .cast_into::<PyBytes>()?;
        Ok(Self(encoded.as_bytes().to_vec()))
    }
}

impl PyStubType for WorkflowIdentifier {
    fn type_output() -> TypeInfo {
        annotation("str")
    }
}

impl WorkflowIdentifier {
    fn is_safe(&self) -> bool {
        self.0.split_first().is_some_and(|(first, rest)| {
            first.is_ascii_alphanumeric()
                && rest
                    .iter()
                    .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'_' | b'.' | b'-'))
        })
    }
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_workflow_batch_id",
        parameters: &[
            parameter("value", || annotation("str | None")),
        ],
        r#return: TypeInfo::none,
        doc: "Validate the optional filesystem-safe batch identifier.",
        ..FUNCTION_STUB
    }
}

#[pyfunction(signature = (value))]
pub(crate) fn validate_workflow_batch_id(value: Option<WorkflowIdentifier>) -> PyResult<()> {
    if value.is_some_and(|value| !value.is_safe()) {
        return Err(validation_error(
            "batch_id must be a filesystem-safe identifier",
        ));
    }
    Ok(())
}

type TranscodeReferences = BTreeMap<WorkflowIdentifier, (Option<WorkflowIdentifier>, bool)>;
type StreamingReferences =
    BTreeMap<WorkflowIdentifier, (Option<WorkflowIdentifier>, Option<WorkflowIdentifier>)>;

fn invalid_identifiers_error<'a>(
    py: Python<'_>,
    diagnostic: &str,
    identifiers: impl IntoIterator<Item = &'a WorkflowIdentifier>,
) -> PyResult<()> {
    let mut identifiers = identifiers.into_iter().peekable();
    if identifiers.peek().is_none() {
        return Ok(());
    }
    let mut message = diagnostic.as_bytes().to_vec();
    message.extend_from_slice(b": ");
    while let Some(identifier) = identifiers.next() {
        message.extend_from_slice(&identifier.0);
        if identifiers.peek().is_some() {
            message.extend_from_slice(b", ");
        }
    }
    let message = PyBytes::new(py, &message)
        .call_method1("decode", ("utf-8", "surrogatepass"))?
        .unbind();
    Err(validation_error((message,)))
}

fn validate_identifiers<'a>(
    py: Python<'_>,
    identifiers: impl Iterator<Item = &'a WorkflowIdentifier>,
) -> PyResult<()> {
    let mut invalid: Vec<_> = identifiers
        .filter(|identifier| !identifier.is_safe())
        .collect();
    invalid.sort_unstable();
    invalid_identifiers_error(py, "invalid import job identifiers", invalid)
}

fn validate_references<'a>(
    py: Python<'_>,
    diagnostic: &str,
    references: impl Iterator<Item = &'a WorkflowIdentifier>,
) -> PyResult<()> {
    let invalid: BTreeSet<_> = references.collect();
    invalid_identifiers_error(py, diagnostic, invalid)
}

/// Validate job identifiers and dependencies in the established diagnostic order.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_workflow_job_references(
    py: Python<'_>,
    video_imports: Vec<WorkflowIdentifier>,
    report_imports: Vec<WorkflowIdentifier>,
    transcodes: TranscodeReferences,
    streaming: StreamingReferences,
) -> PyResult<()> {
    validate_identifiers(
        py,
        video_imports
            .iter()
            .chain(&report_imports)
            .chain(transcodes.keys())
            .chain(streaming.keys()),
    )?;
    let known_video_imports: HashSet<_> = video_imports.iter().collect();
    validate_references(
        py,
        "unknown video import job references",
        transcodes
            .values()
            .filter_map(|(reference, _)| reference.as_ref())
            .chain(
                streaming
                    .values()
                    .filter_map(|(reference, _)| reference.as_ref()),
            )
            .filter(|reference| !known_video_imports.contains(reference)),
    )?;
    let transcode_references = streaming
        .values()
        .filter_map(|(_, reference)| reference.as_ref());
    validate_references(
        py,
        "unknown video transcode job references",
        transcode_references
            .clone()
            .filter(|reference| !transcodes.contains_key(*reference)),
    )?;
    validate_references(
        py,
        "HLS jobs cannot depend on non-applying video transcodes",
        transcode_references
            .filter(|reference| transcodes.get(*reference).is_some_and(|(_, apply)| !apply)),
    )
}

/// Require exactly one source for a video workflow job.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_workflow_video_reference(
    has_video_id: bool,
    has_import_job: bool,
    has_transcode_job: bool,
) -> PyResult<()> {
    if [has_video_id, has_import_job, has_transcode_job]
        .into_iter()
        .filter(|present| *present)
        .count()
        != 1
    {
        return Err(validation_error(
            "exactly one of video_id, import_job, or transcode_job is required",
        ));
    }
    Ok(())
}

/// Validate receipt count for a direct video or an upstream dependency.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn workflow_video_reference_input_error(
    has_direct_id: bool,
    receipt_count: usize,
) -> Option<&'static str> {
    match (has_direct_id, receipt_count) {
        (true, 0) | (false, 1) => None,
        (true, _) => Some("Direct video_id jobs cannot have an upstream receipt."),
        (false, _) => Some("Exactly one upstream receipt is required."),
    }
}

enum VideoUpstreamReceipt {
    Import,
    Transcode,
}

impl VideoUpstreamReceipt {
    fn select<T>(import_job: Option<T>, transcode_job: Option<T>) -> Option<(Self, T)> {
        import_job
            .map(|job| (Self::Import, job))
            .or_else(|| transcode_job.map(|job| (Self::Transcode, job)))
    }

    fn directory(self) -> &'static str {
        match self {
            Self::Import => "video",
            Self::Transcode => "video_transcode",
        }
    }

    fn receipt_type(self) -> &'static str {
        match self {
            Self::Import => "import",
            Self::Transcode => "transcode",
        }
    }
}

fn receipt_target(directory: &str, job: &str) -> String {
    format!("{directory}/{job}.json")
}

/// Return Snakemake receipt patterns and sorted job identifiers in stage order.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn plan_workflow_receipt_targets(
    video_imports: Vec<String>,
    report_imports: Vec<String>,
    transcodes: Vec<String>,
    streaming: Vec<String>,
) -> Vec<(String, Vec<String>)> {
    [
        (VideoUpstreamReceipt::Import.directory(), video_imports),
        ("report", report_imports),
        (VideoUpstreamReceipt::Transcode.directory(), transcodes),
        ("video_hls", streaming),
    ]
    .into_iter()
    .map(|(directory, mut jobs)| {
        jobs.sort_unstable();
        (receipt_target(directory, "{job}"), jobs)
    })
    .collect()
}

inventory::submit! {
    PyFunctionInfo {
        name: "plan_workflow_upstream_receipt_target",
        parameters: &[
            parameter("import_job", || annotation("str | None")),
            parameter("transcode_job", || annotation("str | None")),
        ],
        r#return: || annotation("typing.Optional[str]"),
        doc: "Return the receipt target for a validated upstream job, if present.",
        ..FUNCTION_STUB
    }
}

/// Return the receipt target for a validated upstream job, if present.
#[pyfunction(signature = (import_job, transcode_job))]
pub(crate) fn plan_workflow_upstream_receipt_target(
    import_job: Option<&str>,
    transcode_job: Option<&str>,
) -> Option<String> {
    VideoUpstreamReceipt::select(import_job, transcode_job)
        .map(|(stage, job)| receipt_target(stage.directory(), job))
}

inventory::submit! {
    PyFunctionInfo {
        name: "plan_workflow_upstream_receipt",
        parameters: &[
            parameter("import_job", || annotation("str | None")),
            parameter("transcode_job", || annotation("str | None")),
        ],
        r#return: || annotation("tuple[typing.Literal['import', 'transcode'], str] | None"),
        doc: "Select the receipt schema and configured job identifier.",
        ..FUNCTION_STUB
    }
}

#[pyfunction(signature = (import_job, transcode_job))]
pub(crate) fn plan_workflow_upstream_receipt<'py>(
    import_job: Option<Bound<'py, PyString>>,
    transcode_job: Option<Bound<'py, PyString>>,
) -> Option<(&'static str, Bound<'py, PyString>)> {
    VideoUpstreamReceipt::select(import_job, transcode_job)
        .map(|(stage, job)| (stage.receipt_type(), job))
}

/// Check a validated upstream receipt against its configured dependency.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn workflow_upstream_receipt_error<'py>(
    video_import: bool,
    receipt_token: &str,
    receipt_job_id: &Bound<'py, PyString>,
    expected_job_id: &Bound<'py, PyString>,
    path: &Bound<'py, PyString>,
) -> PyResult<Option<Bound<'py, PyString>>> {
    let py = path.py();
    let path_diagnostic = if video_import {
        if receipt_token == "video" && !receipt_job_id.as_any().ne(expected_job_id)? {
            return Ok(None);
        }
        "Video import receipt stage or job identity does not match the configured dependency: "
    } else if receipt_job_id.as_any().ne(expected_job_id)? {
        "Video transcode receipt job identity does not match the configured dependency: "
    } else if receipt_token == "dry_run" {
        return Ok(Some(PyString::new(
            py,
            "A dry-run transcode receipt cannot authorize downstream HLS work.",
        )));
    } else {
        return Ok(None);
    };
    Ok(Some(
        PyString::new(py, path_diagnostic)
            .as_any()
            .add(path)?
            .cast_into::<PyString>()?,
    ))
}

inventory::submit! {
    PyFunctionInfo {
        name: "workflow_current_generation_error",
        parameters: &[
            parameter("source_hash", || annotation("str | None")),
            parameter("processed_hash", || annotation("str | None")),
            parameter("current_source", || annotation("typing.Callable[[], str]")),
            parameter("current_processed", || annotation("typing.Callable[[], str]")),
        ],
        r#return: || annotation("typing.Optional[str]"),
        doc: "Check referenced generations in order, reading only the required video fields.",
        ..FUNCTION_STUB
    }
}

#[pyfunction(signature = (source_hash, processed_hash, current_source, current_processed))]
pub(crate) fn workflow_current_generation_error<'py>(
    source_hash: Option<&Bound<'py, PyString>>,
    processed_hash: Option<&Bound<'py, PyString>>,
    current_source: &Bound<'py, PyAny>,
    current_processed: &Bound<'py, PyAny>,
) -> PyResult<Option<&'static str>> {
    for (expected, current, diagnostic) in [
        (
            source_hash,
            current_source,
            "Upstream import receipt does not match the current source generation.",
        ),
        (
            processed_hash,
            current_processed,
            "Upstream transcode receipt does not match the current processed video generation.",
        ),
    ] {
        if let Some(expected) = expected {
            if current.call0()?.ne(expected)? {
                return Ok(Some(diagnostic));
            }
        }
    }
    Ok(None)
}

/// Enforce the allowed report suffixes on the path parser's final suffix.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn validate_workflow_report_suffix(suffix: &Bound<'_, PyString>) -> PyResult<()> {
    if crate::reports::text_import::is_report_source_suffix(suffix)? {
        return Ok(());
    }
    Err(validation_error(
        "report source must have a .pdf or .txt suffix",
    ))
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_workflow_utc_timestamp",
        parameters: &[
            parameter("value", || annotation("datetime.datetime")),
        ],
        r#return: TypeInfo::none,
        doc: "Require a receipt timestamp with an explicit UTC offset.",
        ..FUNCTION_STUB
    }
}

#[pyfunction]
pub(crate) fn validate_workflow_utc_timestamp(value: &Bound<'_, PyDateTime>) -> PyResult<()> {
    if value.getattr("tzinfo")?.is_none() || value.call_method0("utcoffset")?.is_none() {
        return Err(validation_error(
            "receipt timestamps must include a UTC offset",
        ));
    }
    let utc_offset = PyDelta::new(value.py(), 0, 0, 0, false)?;
    if value.call_method0("utcoffset")?.ne(utc_offset)? {
        return Err(validation_error("receipt timestamps must use UTC"));
    }
    Ok(())
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_workflow_timestamp_order",
        parameters: &[
            parameter("started_at", || annotation("datetime.datetime")),
            parameter("completed_at", || annotation("datetime.datetime")),
        ],
        r#return: TypeInfo::none,
        doc: "Reject a receipt that completes before it starts.",
        ..FUNCTION_STUB
    }
}

/// Compare datetime values using their exact Python timezone and microsecond semantics.
#[pyfunction]
pub(crate) fn validate_workflow_timestamp_order<'py>(
    started_at: &Bound<'py, PyDateTime>,
    completed_at: &Bound<'py, PyDateTime>,
) -> PyResult<()> {
    if completed_at.lt(started_at)? {
        return Err(validation_error("completed_at cannot precede started_at"));
    }
    Ok(())
}

inventory::submit! {
    PyFunctionInfo {
        name: "validate_workflow_transcode_transition",
        parameters: &[
            parameter("status", || annotation("str")),
            parameter("previous_hash", || annotation("str")),
            parameter("published_hash", || annotation("str")),
            parameter("candidate_hash", || annotation("str | None")),
        ],
        r#return: TypeInfo::none,
        doc: "Validate generation hashes in a processed-video transcode receipt.",
        ..FUNCTION_STUB
    }
}

#[pyfunction(signature = (status, previous_hash, published_hash, candidate_hash))]
pub(crate) fn validate_workflow_transcode_transition(
    status: &str,
    previous_hash: &str,
    published_hash: &str,
    candidate_hash: Option<&str>,
) -> PyResult<()> {
    if matches!(status, "changed" | "dry_run") && candidate_hash.is_none() {
        return Err(validation_error(format!(
            "{status} requires a candidate generation"
        )));
    }
    match status {
        "changed" if candidate_hash != Some(published_hash) => Err(validation_error(
            "changed transcode candidate must be the published generation",
        )),
        "dry_run" | "skipped_not_smaller" | "skipped_same_hash"
            if published_hash != previous_hash =>
        {
            Err(validation_error(
                "a non-publishing transcode must retain the previous generation",
            ))
        }
        "changed" | "dry_run" | "skipped_not_smaller" | "skipped_same_hash" => Ok(()),
        _ => Err(validation_error("unsupported transcode receipt status")),
    }
}
