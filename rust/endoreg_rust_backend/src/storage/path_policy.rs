use crate::stubs::{annotation, parameter, FUNCTION_STUB};
use pyo3::prelude::*;
use pyo3::pybacked::PyBackedBytes;
use pyo3::types::{PyBytes, PyString};
use pyo3_stub_gen::{
    derive::gen_stub_pyfunction, inventory, type_info::PyFunctionInfo, PyStubType,
};

enum RelativePathError {
    Absolute,
    ParentTraversal,
}

fn normalize(path: &[u8]) -> Result<Vec<u8>, RelativePathError> {
    if path.starts_with(b"/") {
        return Err(RelativePathError::Absolute);
    }

    let mut normalized = Vec::with_capacity(path.len());
    for part in path.split(|&byte| byte == b'/') {
        match part {
            b"" | b"." => continue,
            b".." => return Err(RelativePathError::ParentTraversal),
            _ => (),
        }
        if !normalized.is_empty() {
            normalized.push(b'/');
        }
        normalized.extend_from_slice(part);
    }
    Ok(normalized)
}

inventory::submit! {
    PyFunctionInfo {
        name: "normalize_relative_posix_path",
        parameters: &[
            parameter("raw", <PyBackedBytes as PyStubType>::type_input),
        ],
        r#return: || annotation("tuple[typing.Literal['absolute', 'parent_traversal', 'relative'], bytes]"),
        doc: "Classify and normalize a relative POSIX path without filesystem access.",
        ..FUNCTION_STUB
    }
}

/// Classify and normalize a relative POSIX path without filesystem access.
#[pyfunction]
pub(crate) fn normalize_relative_posix_path(
    py: Python<'_>,
    raw: PyBackedBytes,
) -> (&'static str, Py<PyBytes>) {
    let (status, normalized) = match py.detach(move || normalize(&raw)) {
        Ok(path) => ("relative", path),
        Err(RelativePathError::Absolute) => ("absolute", Vec::new()),
        Err(RelativePathError::ParentTraversal) => ("parent_traversal", Vec::new()),
    };
    (status, PyBytes::new(py, &normalized).unbind())
}

/// Produce one manifest path token with Python's per-character Unicode rules.
#[gen_stub_pyfunction]
#[pyfunction]
pub(crate) fn sanitize_runtime_manifest_token(value: &Bound<'_, PyString>) -> PyResult<String> {
    let mut token = String::new();
    for character in value.call_method0("strip")?.try_iter()? {
        let character = character?;
        if character.call_method0("isalnum")?.is_truthy()? {
            let lowercase = character.call_method0("lower")?.cast_into::<PyString>()?;
            token.push_str(lowercase.to_str()?);
        } else if character.eq("-")? {
            token.push('-');
        } else {
            token.push('_');
        }
    }

    let trimmed = token.trim_matches('_');
    Ok(if trimmed.is_empty() {
        "artifact"
    } else {
        trimmed
    }
    .to_owned())
}
