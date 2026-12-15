//! Outcome aggregation and rejection policy for processed video transcoding.

use num_bigint::BigInt;
use pyo3::exceptions::PyUnicodeEncodeError;
use pyo3::prelude::*;
use pyo3::types::PyString;
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction,
    inventory,
    type_info::{ArgInfo, PyFunctionInfo},
    TypeInfo,
};

#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn summarize_processed_transcode_statuses(
    statuses: Vec<Bound<'_, PyString>>,
) -> PyResult<(usize, usize, usize, usize, usize)> {
    let selected = statuses.len();
    let (mut changed, mut dry_run, mut skipped, mut failed) = (0, 0, 0, 0);
    for status in statuses {
        match status.to_str() {
            Ok("changed") => changed += 1,
            Ok("dry_run") => dry_run += 1,
            Ok("failed") => failed += 1,
            Ok(_) => skipped += 1,
            Err(error) if error.is_instance_of::<PyUnicodeEncodeError>(status.py()) => {
                skipped += 1;
            }
            Err(error) => return Err(error),
        }
    }
    Ok((selected, changed, dry_run, skipped, failed))
}

inventory::submit! {
    PyFunctionInfo {
        name: "evaluate_processed_transcode_candidate",
        args: &[
            ArgInfo { name: "old_size", r#type: || TypeInfo::builtin("int") },
            ArgInfo { name: "new_size", r#type: || TypeInfo::builtin("int") },
            ArgInfo { name: "allow_larger", r#type: || TypeInfo::builtin("bool") },
            ArgInfo { name: "original_hash", r#type: || TypeInfo::builtin("str") },
            ArgInfo {
                name: "read_hash",
                r#type: || TypeInfo::with_module("collections.abc.Callable[[], str]", "collections.abc".into()),
            },
            ArgInfo {
                name: "hash_conflicts",
                r#type: || TypeInfo::with_module("collections.abc.Callable[[str], bool]", "collections.abc".into()),
            },
        ],
        r#return: || TypeInfo::with_module(
            "tuple[typing.Literal['skipped_not_smaller', 'skipped_same_hash', 'failed'] | None, str, str]",
            "typing".into(),
        ),
        doc: "Check size, calculate the digest and check for collisions in that order.",
        signature: None,
        module: None,
    }
}

#[pyfunction]
pub(crate) fn evaluate_processed_transcode_candidate<'py>(
    old_size: BigInt,
    new_size: BigInt,
    allow_larger: bool,
    original_hash: &Bound<'py, PyString>,
    read_hash: &Bound<'py, PyAny>,
    hash_conflicts: &Bound<'py, PyAny>,
) -> PyResult<(Option<&'static str>, Bound<'py, PyString>, &'static str)> {
    if !allow_larger && new_size >= old_size {
        return Ok((
            Some("skipped_not_smaller"),
            PyString::new_bound(original_hash.py(), ""),
            "transcoded output is not smaller",
        ));
    }
    let new_hash = read_hash.call0()?.downcast_into::<PyString>()?;
    if new_hash.as_any().eq(original_hash)? {
        return Ok((
            Some("skipped_same_hash"),
            new_hash,
            "transcoded output hash matches existing processed hash",
        ));
    }
    if hash_conflicts.call1((&new_hash,))?.is_truthy()? {
        return Ok((
            Some("failed"),
            new_hash,
            "processed_video_hash already exists on another video",
        ));
    }
    Ok((None, new_hash, ""))
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn admit_transcode_generation(
    name: &str,
    hash: &str,
    expected: (Option<String>, Option<String>),
) -> PyResult<bool> {
    if expected.0.as_deref().is_some_and(|v| v != name)
        || expected.1.as_deref().is_some_and(|v| v != hash)
    {
        return Err(pyo3::exceptions::PyRuntimeError::new_err(
            "Queued processed source generation no longer matches.",
        ));
    }
    Ok(!name.is_empty())
}

#[pyo3_stub_gen::derive::gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn transcode_stage(current: &str, next: &str) -> PyResult<String> {
    match (current, next) {
        ("materializing", "cleanup" | "materializing" | "transcoding")
        | ("cleanup", "materializing")
        | ("transcoding", "validating")
        | ("validating", "publishing")
        | ("publishing", "rebuilding_playback")
        | ("rebuilding_playback", "cleanup") => Ok(next.to_owned()),
        _ => Err(crate::errors::state_transition_error(
            "Invalid processed transcode stage",
        )),
    }
}
